"""SeedVR2 C++ Gaudi2 Video Upscaler Manager for Frame Studio."""
from __future__ import annotations

import json
import os
import pwd
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional

from engine_manager import CARDS, LOG_DIR, manager as engine_manager

SEEDVR2_BIN = Path('/nvme/media-tools/seedvr2_cpp/build/seedvr2_upscale')
SEEDVR2_DIT = Path('/nvme/models/SeedVR2/packs/seedvr2_3b_dit_fp8.g2w')
SEEDVR2_VAE = Path('/nvme/models/SeedVR2/packs/seedvr2_vae_bf16.g2w')
SEEDVR2_RECIPES = Path('/nvme/media-tools/recipes_seedvr2')
FFMPEG_WRAPPER = Path('/nvme/media-tools/ffmpeg-sys.sh')
OUTPUT_DIR = Path('/nvme/media-tools/outputs/upscaled')
STATE_FILE = Path('/data/frame-studio/data/upscale_jobs.json')

RES_SHORT_EDGE = {
    '1080p': 1080,
    '2k': 1440,
    '4k': 2160,
}

def _leonardo_ids():
    pw = pwd.getpwnam('leonardo')
    return pw.pw_uid, pw.pw_gid

def _demote_to_leonardo():
    uid, gid = _leonardo_ids()
    os.setgid(gid)
    os.setuid(uid)

def _chown_leonardo(p: Path):
    try:
        uid, gid = _leonardo_ids()
        os.chown(p, uid, gid)
    except Exception:
        pass

def _probe_video(path: Path):
    try:
        out = subprocess.check_output(
            ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
             '-show_entries', 'stream=width,height,r_frame_rate:format=duration',
             '-of', 'json', str(path)],
            text=True, timeout=10
        )
        d = json.loads(out)
        st = (d.get('streams') or [{}])[0]
        w = int(st.get('width') or 1024)
        h = int(st.get('height') or 576)
        fps_str = str(st.get('r_frame_rate') or '24/1')
        if '/' in fps_str:
            a, b = fps_str.split('/', 1)
            fps = int(round(float(a) / max(1.0, float(b))))
        else:
            fps = int(round(float(fps_str)))
        dur = float((d.get('format') or {}).get('duration') or 0.0)
        return w, h, max(1, fps), dur
    except Exception:
        return 1024, 576, 24, 0.0

def _calc_target_dims(in_w: int, in_h: int, target_res: str):
    short_target = RES_SHORT_EDGE.get(target_res, 1080)
    if in_w >= in_h:
        out_h = short_target
        out_w = int(round(out_h * (in_w / max(1, in_h))))
    else:
        out_w = short_target
        out_h = int(round(out_w * (in_h / max(1, in_w))))
    # Align to 16 (standard 16:9 -> 1920x1080 / 2560x1440 / 3840x2160)
    if target_res == '1080p' and in_w * 9 == in_h * 16:
        return 1920, 1080
    if target_res == '1080p' and in_h * 9 == in_w * 16:
        return 1080, 1920
    if target_res == '2k' and in_w * 9 == in_h * 16:
        return 2560, 1440
    if target_res == '4k' and in_w * 9 == in_h * 16:
        return 3840, 2160
    out_w = max(64, (out_w // 16) * 16)
    out_h = max(64, (out_h // 16) * 16)
    return out_w, out_h

class UpscaleManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._jobs: Dict[str, dict] = {}
        self._procs: Dict[str, subprocess.Popen] = {}
        self._queues: Dict[str, queue.Queue] = {
            'card0': queue.Queue(),
            'card1': queue.Queue(),
        }
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        _chown_leonardo(OUTPUT_DIR)
        os.chmod(OUTPUT_DIR, 0o755)
        self._load()
        for cid in ('card0', 'card1'):
            t = threading.Thread(target=self._worker, args=(cid,), daemon=True, name=f'upscale-{cid}')
            t.start()

    def _load(self):
        if not STATE_FILE.exists():
            return
        try:
            items = json.loads(STATE_FILE.read_text(encoding='utf-8'))
            for j in items:
                if j.get('status') in ('queued', 'running'):
                    j['status'] = 'interrupted'
                    j['progress'] = '服务重启导致任务中断'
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

    def submit(self, media_row: dict, item_name: str, target_res: str = '1080p',
               batch: int = 5, gpu_card: str = 'card0', color_fix: bool = True, face_restore: bool = False) -> dict:
        if gpu_card not in ('card0', 'card1'):
            gpu_card = 'card0'
        if target_res != 'face_only' and target_res not in RES_SHORT_EDGE:
            target_res = '1080p'
        batch = 1 if int(batch) <= 1 else 5
        tid = uuid.uuid4().hex[:12]
        raw_p = Path(media_row['path'])
        src_path = raw_p if raw_p.is_absolute() else (Path('/data/frame-studio/data/media') / raw_p)
        in_w, in_h, fps, dur = _probe_video(src_path)
        out_w, out_h = (in_w, in_h) if target_res == 'face_only' else _calc_target_dims(in_w, in_h, target_res)
        safe_name = re.sub(r'[^\w\u4e00-\u9fff-]+', '_', item_name or 'video').strip('_')[:40] or 'video'
        fr_sfx = "_face" if (face_restore or target_res == "face_only") else ""
        out_path = OUTPUT_DIR / f"{safe_name}_{target_res}{fr_sfx}_{tid}.mp4"
        job = {
            'id': tid,
            'workspace': media_row.get('workspace', ''),
            'media_id': media_row['id'],
            'item_name': item_name or media_row.get('name', '视频'),
            'input_path': str(src_path),
            'output_path': str(out_path),
            'in_size': f'{in_w}x{in_h}',
            'out_size': f'{out_w}x{out_h}',
            'out_w': out_w,
            'out_h': out_h,
            'fps': fps,
            'duration': round(dur, 2),
            'target_res': target_res,
            'batch': batch,
            'color_fix': bool(color_fix),
            'face_restore': bool(face_restore or target_res == 'face_only'),
            'gpu_card': gpu_card,
            'log_file': f'{gpu_card}_seedvr2.log',
            'status': 'queued',
            'progress': f'排队中（{CARDS[gpu_card]["label"]}）',
            'error': '',
            'created': time.time(),
            'started': 0.0,
            'finished': 0.0,
            'elapsed_s': 0.0,
            'output_bytes': 0,
        }
        with self._lock:
            self._jobs[tid] = job
            self._save()
        self._queues[gpu_card].put(tid)
        return dict(job)

    def cancel(self, tid: str) -> bool:
        with self._lock:
            j = self._jobs.get(tid)
            if not j:
                return False
            if j['status'] == 'queued':
                j['status'] = 'cancelled'
                j['progress'] = '已取消'
                self._save()
                return True
            proc = self._procs.get(tid)
            if proc and proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                j['status'] = 'cancelled'
                j['progress'] = '已手动中止'
                self._save()
                return True
        return False

    def has_active_for_workspace(self, workspace_id: str, media_ids: set[str]) -> bool:
        with self._lock:
            for j in self._jobs.values():
                if j.get('status') in ('queued', 'running') and (
                    j.get('workspace') == workspace_id or j.get('media_id') in media_ids
                ):
                    return True
        return False

    def delete_workspace_jobs(self, workspace_id: str, media_ids: set[str]) -> tuple[int, list[str]]:
        removed_paths: list[str] = []
        with self._lock:
            to_del = [
                k for k, v in self._jobs.items()
                if v.get('status') not in ('queued', 'running') and (
                    v.get('workspace') == workspace_id or v.get('media_id') in media_ids
                )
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

    def _worker(self, card_id: str):
        q = self._queues[card_id]
        while True:
            tid = q.get()
            try:
                self._run_one(card_id, tid)
            except Exception as e:
                self._update(tid, status='failed', error=str(e), progress='超分失败', finished=time.time())
            finally:
                q.task_done()

    def _run_one(self, card_id: str, tid: str):
        j = self.get_job(tid)
        if not j or j['status'] == 'cancelled':
            return
        t0 = time.time()
        face_only = (j.get('target_res') == 'face_only')
        want_fr = bool(j.get('face_restore'))
        if face_only:
            self._update(tid, status='running', started=t0, progress=f'正在释放 {CARDS[card_id]["label"]} 显存并启动 Gaudi2 HPU 人脸精修…')
            engine_manager.stop_card(card_id)
        else:
            self._update(tid, status='running', started=t0, progress=f'正在释放 {CARDS[card_id]["label"]} 显存并启动 SeedVR2…')
            engine_manager.stop_card(card_id)

        # Stage a world-readable copy of input video so demoted leonardo user can read it
        stage_dir = Path('/tmp/frame-studio-upscale-stage')
        stage_dir.mkdir(parents=True, exist_ok=True)
        _chown_leonardo(stage_dir)
        os.chmod(stage_dir, 0o775)
        staged_in = stage_dir / f'{tid}_in.mp4'
        shutil.copy2(j['input_path'], staged_in)
        os.chmod(staged_in, 0o644)

        LOG_DIR.mkdir(parents=True, exist_ok=True)
        _chown_leonardo(LOG_DIR)
        os.chmod(LOG_DIR, 0o755)
        log_path = LOG_DIR / f'{card_id}_seedvr2.log'

        seedvr2_out = str(stage_dir / f'{tid}_sr.mp4') if (want_fr and not face_only) else j['output_path']
        if face_only:
            cmd = [
                '/nvme/media-tools/hpu-venv/bin/python', '/nvme/media-tools/face_restore_hpu.py',
                '--input', str(staged_in), '--output', j['output_path'],
                '--weight', '0.75', '--batch-size', '8',
            ]
        else:
            cmd = [
                str(SEEDVR2_BIN),
                '--input', str(staged_in),
                '--output', seedvr2_out,
                '--dit', str(SEEDVR2_DIT),
                '--vae', str(SEEDVR2_VAE),
                '--ffmpeg', str(FFMPEG_WRAPPER),
                '--width', str(j['out_w']),
                '--height', str(j['out_h']),
                '--fps', str(j['fps']),
                '--batch', str(j['batch']),
            ]
            if not j.get('color_fix', True):
                cmd.append('--no-color-fix')

        env = os.environ.copy()
        env['G2E_PCI_BUS_ID'] = CARDS[card_id]['pci']
        env['G2E_RECIPE_CACHE'] = str(SEEDVR2_RECIPES)
        env['HOME'] = '/home/leonardo'
        env['GC_KERNEL_PATH'] = '/usr/lib/habanalabs/libtpc_kernels.so'
        env['HABANA_PLUGINS_LIB_PATH'] = '/opt/habanalabs/habana_plugins'
        env['PT_HPU_LAZY_MODE'] = '1'
        env['PT_HPU_RECIPE_CACHE_CONFIG'] = '/nvme/media-tools/recipes_gfpgan,false,1024,false'

        with open(log_path, 'ab') as lf:
            hdr = f"\n=== [SeedVR2] job={tid} {j['item_name']} {j['in_size']} -> {j['out_size']} batch={j['batch']} on {card_id} ===\n"
            lf.write(hdr.encode('utf-8'))
            lf.flush()

        proc = subprocess.Popen(
            cmd,
            cwd='/nvme/media-tools',
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            preexec_fn=_demote_to_leonardo,
            start_new_session=True,
            text=True,
            errors='replace',
            bufsize=1,
        )
        with self._lock:
            self._procs[tid] = proc
        engine_manager.set_busy(card_id, True)
        try:
            with open(log_path, 'a', encoding='utf-8', errors='replace') as lf:
                for line in proc.stdout:
                    lf.write(line)
                    lf.flush()
                    s = line.strip()
                    if s and (s.startswith('[') or 'batch' in s.lower() or 'frame' in s.lower() or 'done' in s.lower()):
                        self._update(tid, progress=s[:140], elapsed_s=round(time.time() - t0, 1))
            rc = proc.wait()
            if rc == 0 and want_fr and not face_only:
                self._update(tid, progress='SeedVR2 超分完成，正在 Gaudi2 HPU 上极速精修人脸（GFPGAN v1.4）…', elapsed_s=round(time.time() - t0, 1))
                fr_cmd = [
                    '/nvme/media-tools/hpu-venv/bin/python', '/nvme/media-tools/face_restore_hpu.py',
                    '--input', seedvr2_out, '--output', j['output_path'],
                    '--weight', '0.75', '--batch-size', '8',
                ]
                proc2 = subprocess.Popen(
                    fr_cmd, cwd='/nvme/media-tools', env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    preexec_fn=_demote_to_leonardo, start_new_session=True,
                    text=True, errors='replace', bufsize=1,
                )
                with self._lock:
                    self._procs[tid] = proc2
                with open(log_path, 'a', encoding='utf-8', errors='replace') as lf:
                    for line in proc2.stdout:
                        lf.write(line); lf.flush()
                        s = line.strip()
                        if s.startswith('[face_restore_hpu]'):
                            self._update(tid, progress=s[:140], elapsed_s=round(time.time() - t0, 1))
                rc = proc2.wait()
                try:
                    Path(seedvr2_out).unlink(missing_ok=True)
                except Exception:
                    pass
        finally:
            engine_manager.set_busy(card_id, False)
            with self._lock:
                self._procs.pop(tid, None)
            try:
                staged_in.unlink(missing_ok=True)
            except Exception:
                pass

        cur = self.get_job(tid)
        if cur and cur['status'] == 'cancelled':
            return
        out_p = Path(j['output_path'])
        elapsed = round(time.time() - t0, 1)
        if rc == 0 and out_p.exists() and out_p.stat().st_size > 1000:
            self._update(
                tid,
                status='completed',
                progress=f"超分完成（{j['out_size']}，耗时 {elapsed}s）",
                finished=time.time(),
                elapsed_s=elapsed,
                output_bytes=out_p.stat().st_size,
            )
        else:
            self._update(
                tid,
                status='failed',
                error=f'SeedVR2 退出码 {rc}，请查看显卡日志 {card_id}_seedvr2.log',
                progress='超分失败',
                finished=time.time(),
                elapsed_s=elapsed,
            )

upscale_manager = UpscaleManager()
