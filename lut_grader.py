"""FFmpeg 3D LUT (.cube) Color Grading Manager for Frame Studio (CPU, 0 HBM)."""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional

LUT_DIR = Path('/nvme/media-tools/luts')
OUTPUT_DIR = Path('/nvme/media-tools/outputs/lut_graded')
FFMPEG_WRAPPER = Path('/nvme/media-tools/ffmpeg-sys.sh')
STATE_FILE = Path('/data/frame-studio/data/lut_jobs.json')

FRIENDLY_NAMES = {
    'fuji_xtrans_iii_classic_chrome.cube': '富士 Classic Chrome（微单经典正片 · 去 AI 味）',
    'kodak_portra_400.cube': '柯达 Portra 400（暖调人像胶片）',
}

def list_luts() -> List[dict]:
    LUT_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    for p in sorted(LUT_DIR.glob('*.cube'), key=lambda x: x.name.lower()):
        out.append({
            'name': p.name,
            'label': FRIENDLY_NAMES.get(p.name, p.stem),
            'size': p.stat().st_size,
            'path': str(p),
        })
    return out

class LutManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._jobs: Dict[str, dict] = {}
        self._q: queue.Queue = queue.Queue()
        LUT_DIR.mkdir(parents=True, exist_ok=True)
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(OUTPUT_DIR, 0o755)
        self._load()
        t = threading.Thread(target=self._worker, daemon=True, name='lut-grader')
        t.start()

    def _load(self):
        if not STATE_FILE.exists():
            return
        try:
            for j in json.loads(STATE_FILE.read_text(encoding='utf-8')):
                if j.get('status') in ('queued', 'running'):
                    j['status'] = 'interrupted'
                self._jobs[j['id']] = j
        except Exception:
            pass

    def _save(self):
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            data = sorted(self._jobs.values(), key=lambda x: x.get('created', 0), reverse=True)[:100]
            STATE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        except Exception:
            pass

    def list_jobs(self) -> List[dict]:
        with self._lock:
            return sorted([dict(j) for j in self._jobs.values()], key=lambda x: x.get('created', 0), reverse=True)

    def get_job(self, tid: str) -> Optional[dict]:
        with self._lock:
            j = self._jobs.get(tid)
            return dict(j) if j else None

    def submit(self, src_path: Path, item_name: str, lut_name: str, strength: float = 0.75) -> dict:
        if not lut_name or '/' in lut_name or '\\' in lut_name or not lut_name.endswith('.cube'):
            raise ValueError('无效的 LUT 文件名')
        lut_path = LUT_DIR / lut_name
        if not lut_path.exists():
            raise ValueError(f'LUT 文件不存在：{lut_name}')
        strength = max(0.05, min(1.0, float(strength)))
        tid = uuid.uuid4().hex[:12]
        safe_name = re.sub(r'[^\w\u4e00-\u9fff-]+', '_', item_name or 'video').strip('_')[:40] or 'video'
        lut_tag = re.sub(r'[^\w-]+', '_', lut_path.stem)[:24]
        out_path = OUTPUT_DIR / f"{safe_name}_{lut_tag}_{int(round(strength*100))}pct_{tid}.mp4"
        job = {
            'id': tid,
            'item_name': item_name or src_path.name,
            'input_path': str(src_path),
            'output_path': str(out_path),
            'lut_name': lut_name,
            'lut_label': FRIENDLY_NAMES.get(lut_name, lut_path.stem),
            'strength': round(strength, 2),
            'status': 'queued',
            'progress': '排队中…',
            'error': '',
            'created': time.time(),
            'elapsed_s': 0.0,
            'output_bytes': 0,
        }
        with self._lock:
            self._jobs[tid] = job
            self._save()
        self._q.put(tid)
        return dict(job)

    def has_active_for_inputs(self, input_paths: set[str]) -> bool:
        if not input_paths:
            return False
        with self._lock:
            for j in self._jobs.values():
                if j.get('status') in ('queued', 'running') and j.get('input_path') in input_paths:
                    return True
        return False

    def delete_by_inputs(self, input_paths: set[str]) -> tuple[int, list[str]]:
        if not input_paths:
            return 0, []
        removed_paths: list[str] = []
        with self._lock:
            to_del = [
                k for k, v in self._jobs.items()
                if v.get('status') not in ('queued', 'running') and v.get('input_path') in input_paths
            ]
            for k in to_del:
                out_p = self._jobs[k].get('output_path', '')
                if out_p:
                    removed_paths.append(out_p)
                self._jobs.pop(k, None)
            if to_del:
                self._save()
        for p in removed_paths:
            try:
                Path(p).unlink(missing_ok=True)
            except Exception:
                pass
        return len(to_del), removed_paths

    def delete_job(self, tid: str, delete_file: bool = True) -> bool:
        with self._lock:
            j = self._jobs.get(tid)
            if not j or j.get('status') in ('queued', 'running'):
                return False
            out_p = j.get('output_path', '')
            self._jobs.pop(tid, None)
            self._save()
        if delete_file and out_p:
            try:
                Path(out_p).unlink(missing_ok=True)
            except Exception:
                pass
        return True

    def clear_history(self, delete_files: bool = False) -> int:
        removed_paths = []
        with self._lock:
            to_del = [k for k, v in self._jobs.items() if v.get('status') not in ('queued', 'running')]
            for k in to_del:
                out_p = self._jobs[k].get('output_path', '')
                if out_p:
                    removed_paths.append(out_p)
                self._jobs.pop(k, None)
            if to_del:
                self._save()
        if delete_files:
            for out_p in removed_paths:
                try:
                    Path(out_p).unlink(missing_ok=True)
                except Exception:
                    pass
        return len(to_del)

    def _update(self, tid: str, **kw):
        with self._lock:
            if tid in self._jobs:
                self._jobs[tid].update(kw)
                self._save()

    def _worker(self):
        while True:
            tid = self._q.get()
            try:
                self._run_one(tid)
            except Exception as e:
                self._update(tid, status='failed', error=str(e), progress='调色失败')
            finally:
                self._q.task_done()

    def _run_one(self, tid: str):
        j = self.get_job(tid)
        if not j:
            return
        t0 = time.time()
        self._update(tid, status='running', progress='正在套用 3D LUT 并封装（48kHz 音频对齐）…')
        lut_path = LUT_DIR / j['lut_name']
        w = float(j['strength'])
        if w >= 0.999:
            vf = f"[0:v]lut3d={lut_path}[out]"
        else:
            a = round(1.0 - w, 4)
            b = round(w, 4)
            vf = f"[0:v]split[orig][forlut];[forlut]lut3d={lut_path}[graded];[orig][graded]blend=all_expr='A*{a}+B*{b}'[out]"

        cmd = [
            str(FFMPEG_WRAPPER), '-nostdin', '-y', '-loglevel', 'error',
            '-i', j['input_path'],
            '-filter_complex', vf,
            '-map', '[out]', '-map', '0:a?',
            '-c:v', 'libx264', '-preset', 'medium', '-crf', '17', '-pix_fmt', 'yuv420p',
            '-c:a', 'aac', '-ar', '48000', '-ac', '2', '-b:a', '192k',
            '-movflags', '+faststart',
            j['output_path'],
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        elapsed = round(time.time() - t0, 1)
        out_p = Path(j['output_path'])
        if res.returncode == 0 and out_p.exists() and out_p.stat().st_size > 1000:
            self._update(
                tid, status='completed',
                progress=f"调色完成（强度 {int(round(w*100))}%，耗时 {elapsed}s）",
                elapsed_s=elapsed, output_bytes=out_p.stat().st_size
            )
        else:
            err = (res.stderr or f'ffmpeg 退出码 {res.returncode}').strip()[-300:]
            self._update(tid, status='failed', error=err, progress='调色失败', elapsed_s=elapsed)

lut_manager = LutManager()
