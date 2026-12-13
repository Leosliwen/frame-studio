"""On-demand Gaudi2 dual-card inference engine manager for Frame Studio.

Automatically starts, reuses, or switches native GaudiInfer engines on Card 0 (0000:02:00.0)
and Card 1 (0000:03:00.0) when a generation job runs—no manual systemctl start/stop needed.

Supported engines:
  - 'qwen-image': g2e_qwen21_server (Qwen-Image-2.1-Turbo)
  - 'h3-fl2va'  : g2e_h3_server (MiniMax-H3 T2VA + FL2VA + 8-step Turbo LoRA)
  - 'h3-ref2va' : g2e_h3_server --ref2va (MiniMax-H3 Ref2VA 1..9 refs + 4-step Turbo LoRA)
"""
from __future__ import annotations

import os
import pwd
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import httpx

def _detect_hl_pci_map() -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        r = subprocess.run(
            ['hl-smi', '--query-aip=index,bus_id', '--format=csv,noheader'],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                parts = [x.strip() for x in line.split(',')]
                if len(parts) >= 2 and parts[0].isdigit():
                    out[f'card{parts[0]}'] = parts[1]
    except Exception:
        pass
    return out

_HL_PCI_MAP = _detect_hl_pci_map()

CARDS = {
    'card0': {
        'label': '卡 0',
        'pci': _HL_PCI_MAP.get('card0', '0000:02:00.0'),
        'ports': {'qwen-image': 8098, 'h3-fl2va': 8097, 'h3-ref2va': 8095},
        'h3_cache': '/nvme/GaudiInfer_qwen4/recipes_h3',
        'qwen_cache': '/nvme/GaudiInfer_qwen4/recipes_qwen21',
    },
    'card1': {
        'label': '卡 1',
        'pci': _HL_PCI_MAP.get('card1', '0000:03:00.0'),
        'ports': {'qwen-image': 8099, 'h3-fl2va': 8096, 'h3-ref2va': 8094},
        'h3_cache': '/nvme/GaudiInfer_qwen4/recipes_h3_card0',
        'qwen_cache': '/nvme/GaudiInfer_qwen4/recipes_qwen21_card1',
    },
}

ENGINE_LABELS = {
    'qwen-image': 'Qwen-Image-2.1-Turbo',
    'h3-fl2va': 'MiniMax-H3 FL2VA（文字/首尾帧）',
    'h3-ref2va': 'MiniMax-H3 Ref2VA Hybrid（多图参考 · FL2VA+Ref2VA b25-49）',
}

# Known systemd units that may occupy each PCI card if started manually
SYSTEMD_UNITS_BY_PCI = {
    '0000:02:00.0': ['gaudiinfer-h3', 'gaudiinfer-h3-ref2va', 'gaudiinfer-card0', 'gaudiinfer-card1'],
    '0000:03:00.0': ['gaudiinfer-qwen21', 'gaudiinfer-h3-card0', 'gaudiinfer-card0', 'gaudiinfer-card1'],
}

GAUDIINFER_DIR = '/nvme/GaudiInfer_qwen4/GaudiInfer'
LOG_DIR = Path('/tmp/frame-studio-engines')



def _chown_leonardo(path: str):
    try:
        pw = pwd.getpwnam('leonardo')
        os.chmod(path, 0o755)
        os.chown(path, pw.pw_uid, pw.pw_gid)
    except Exception:
        pass

_HYBRID_DIT = '/nvme/models/MiniMax-H3/packs/h3_dit_hybrid_b25-49_fp8.g2w'
_HERETIC_TE = '/nvme/models/MiniMax-H3/packs/h3_text_encoder_heretic_fp8.g2w'
_OFFICIAL_TE = '/nvme/models/MiniMax-H3/packs/h3_text_encoder_fp8.g2w'
def _pick_h3_te(env):
    ov = env.get('G2E_H3_TEXT_ENC', '').strip()
    if ov and Path(ov).exists(): return ov
    return _HERETIC_TE if Path(_HERETIC_TE).exists() else _OFFICIAL_TE

def _build_command(engine: str, card_id: str, port: int) -> tuple[list[str], dict[str, str]]:
    card = CARDS[card_id]
    env = os.environ.copy()
    env['G2E_PCI_BUS_ID'] = card['pci']
    env['G2E_H3_MERGE_LORA'] = '0'  # FP8 in-place merge destroys LoRA deltas (ghosting); keep exact BF16 runtime LoRA
    env['HOME'] = '/home/leonardo'
    # Optional per-deployment engine env overrides (e.g. G2E_H3_SPARSE=0 for dense attention A/B)
    try:
        import json as _json
        _ov = Path(__file__).with_name('engine_env.json')
        if _ov.exists():
            env.update({str(k): str(v) for k, v in _json.loads(_ov.read_text()).items()})
    except Exception:
        pass

    if engine == 'qwen-image':
        env['G2E_RECIPE_CACHE'] = card['qwen_cache']
        Path(card['qwen_cache']).mkdir(parents=True, exist_ok=True); _chown_leonardo(card['qwen_cache'])
        cmd = [
            f'{GAUDIINFER_DIR}/build/g2e_qwen21_server',
            '--host', '0.0.0.0',
            '--port', str(port),
            '--served-model-name', 'Qwen/Qwen-Image-2.1-Turbo',
            '--tokenizer', '/nvme/models/Qwen-Image-2.1-Turbo/processor/tokenizer.json',
            '--text-enc', '/nvme/models/Qwen-Image-2.1-Turbo/packs/qwen21_text_encoder_bf16.g2w',
            '--dit', '/nvme/models/Qwen-Image-2.1-Turbo/packs/qwen21_dit_fp8.g2w',
            '--vae', '/nvme/models/Qwen-Image-2.1-Turbo/packs/qwen21_vae_bf16.g2w',
        ]
    elif engine == 'h3-fl2va':
        env['G2E_RECIPE_CACHE'] = card['h3_cache']
        Path(card['h3_cache']).mkdir(parents=True, exist_ok=True); _chown_leonardo(card['h3_cache'])
        cmd = [
            f'{GAUDIINFER_DIR}/build/g2e_h3_server',
            '--host', '0.0.0.0',
            '--port', str(port),
            '--served-model-name', 'MiniMaxAI/MiniMax-H3',
            '--tokenizer', '/nvme/models/MiniMax-H3/FL2VA/tokenizer/tokenizer.json',
            '--text-enc', _pick_h3_te(env),
            '--dit', '/nvme/models/MiniMax-H3/packs/h3_dit_base_fp8.g2w',
            '--vvae', '/nvme/models/MiniMax-H3/packs/h3_video_vae_dec_fp8.g2w',
            '--avae', '/nvme/models/MiniMax-H3/packs/h3_audio_vae_dec.g2w',
            '--lora', '/nvme/models/MiniMax-H3-adapters/LightX2V/minimax_h3_fl2v_turbo_8step_v1.2_768p_bf16.safetensors',
            '--ffmpeg', '/nvme/media-tools/ffmpeg-sys.sh',
        ]
    elif engine == 'h3-ref2va':
        env['G2E_RECIPE_CACHE'] = card['h3_cache']
        Path(card['h3_cache']).mkdir(parents=True, exist_ok=True); _chown_leonardo(card['h3_cache'])
        cmd = [
            f'{GAUDIINFER_DIR}/build/g2e_h3_server',
            '--host', '0.0.0.0',
            '--port', str(port),
            '--served-model-name', 'MiniMaxAI/MiniMax-H3-Ref2VA',
            '--tokenizer', '/nvme/models/MiniMax-H3/FL2VA/tokenizer/tokenizer.json',
            '--text-enc', _pick_h3_te(env),
            # h3-fight: FL2VA base + Ref2VA adaln B25-49 hybrid (drop-in Ref2VA with FL2VA-level fidelity)
            '--dit', (_HYBRID_DIT if Path(_HYBRID_DIT).exists() else '/nvme/models/MiniMax-H3/packs/h3_dit_ref2va_fp8.g2w'),
            '--vvae', '/nvme/models/MiniMax-H3/packs/h3_video_vae_dec_fp8.g2w',
            '--avae', '/nvme/models/MiniMax-H3/packs/h3_audio_vae_dec.g2w',
            '--lora', '/nvme/models/MiniMax-H3-adapters/LightX2V/minimax_h3_ref2v_turbo_4step_v0.1_bf16.safetensors',
            '--ref2va',
            '--ffmpeg', '/nvme/media-tools/ffmpeg-sys.sh',
        ]
    else:
        raise ValueError(f'未知本地推理引擎: {engine}')
    return cmd, env


def _probe_port(port: int, timeout: float = 1.5) -> bool:
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as http:
            r = http.get(f'http://127.0.0.1:{port}/health')
            if r.status_code < 400:
                return True
            r2 = http.get(f'http://127.0.0.1:{port}/v1/models')
            return r2.status_code < 400
    except Exception:
        return False


def _find_pids_on_pci(pci: str) -> list[int]:
    """Find running g2e_* processes whose /proc/<pid>/environ binds G2E_PCI_BUS_ID=<pci>."""
    pids = []
    target = f'G2E_PCI_BUS_ID={pci}'.encode()
    try:
        for entry in os.listdir('/proc'):
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid == os.getpid():
                continue
            try:
                cmdline = Path(f'/proc/{pid}/cmdline').read_bytes()
                if b'g2e_' not in cmdline:
                    continue
                env_raw = Path(f'/proc/{pid}/environ').read_bytes()
                if target in env_raw.split(b'\0'):
                    pids.append(pid)
            except OSError:
                continue
    except OSError:
        pass
    return pids


def _find_systemd_units_on_pci(pci: str) -> list[str]:
    """Stop any systemd gaudiinfer-* units that might auto-restart on this PCI bus."""
    units = []
    for unit in SYSTEMD_UNITS_BY_PCI.get(pci, []):
        try:
            r = subprocess.run(
                ['systemctl', 'is-active', unit],
                capture_output=True, text=True, timeout=5,
            )
            if r.stdout.strip() in ('active', 'activating'):
                # Verify unit actually uses this PCI bus before stopping
                show = subprocess.run(
                    ['systemctl', 'cat', unit],
                    capture_output=True, text=True, timeout=5,
                )
                if pci in show.stdout:
                    units.append(unit)
        except Exception:
            continue
    return units


def _demote_to_leonardo():
    try:
        if os.geteuid() == 0:
            pw = pwd.getpwnam('leonardo')
            os.setgid(pw.pw_gid)
            os.setuid(pw.pw_uid)
    except Exception:
        pass


class GaudiEngineManager:
    def __init__(self):
        self._meta_lock = threading.Lock()
        self._card_locks = {cid: threading.Lock() for cid in CARDS}
        self._state = {
            cid: {'engine': None, 'port': None, 'proc': None, 'busy': False, 'started_at': 0.0}
            for cid in CARDS
        }
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self._detect_existing()

    def _detect_existing(self):
        """Adopt any already-running g2e servers on known ports so restarts are instant."""
        for cid, cfg in CARDS.items():
            for eng, port in cfg['ports'].items():
                if _probe_port(port, timeout=0.8):
                    self._state[cid].update(engine=eng, port=port, proc=None, started_at=time.time())
                    break

    def choose_card(self, engine: str, preferred: str, queue_depths: dict[str, int]) -> str:
        """Choose 'card0' or 'card1' for a job before enqueuing into per-card worker queues."""
        if preferred in CARDS:
            return preferred
        with self._meta_lock:
            pref = 'card0' if engine == 'qwen-image' else 'card1'
            other = 'card1' if pref == 'card0' else 'card0'
            def _load(cid: str) -> int:
                return queue_depths.get(cid, 0) + (1 if self._state[cid]['busy'] else 0)
            # 1. Reuse an IDLE card already running this exact engine (zero switch cost, preserves image+video affinity)
            idle_matching = [
                cid for cid in (pref, other)
                if self._state[cid]['engine'] == engine and _load(cid) == 0
            ]
            if idle_matching:
                return idle_matching[0]
            # 2. Prefer an idle card with no engine loaded yet (spills concurrent 2nd job onto free card!)
            empty = [
                cid for cid in (pref, other)
                if self._state[cid]['engine'] is None and _load(cid) == 0
            ]
            if empty:
                return empty[0]
            # 3. Any other completely idle card (allows 2 concurrent H3 SelfLift jobs across card0 + card1!)
            any_idle = [cid for cid in (pref, other) if _load(cid) == 0]
            if any_idle:
                return any_idle[0]
            # 4. Both cards busy: pick shortest load, preferring matching engine on ties
            return min((pref, other), key=lambda c: (_load(c), 0 if self._state[c]['engine'] == engine else 1, 0 if c == pref else 1))

    def _stop_card_locked(self, card_id: str, report: Optional[Callable[[str], None]] = None):
        st = self._state[card_id]
        pci = CARDS[card_id]['pci']

        # 1. Stop any active systemd unit on this PCI so systemd doesn't respawn it
        for unit in _find_systemd_units_on_pci(pci):
            if report:
                report(f'正在停止 {CARDS[card_id]["label"]} 上的系统服务 {unit} 以释放显存…')
            subprocess.run(['systemctl', 'stop', unit], capture_output=True, timeout=30)

        # 2. Terminate managed child process if alive
        proc = st.get('proc')
        if proc is not None and proc.poll() is None:
            if report:
                report(f'正在释放 {CARDS[card_id]["label"]} 当前模型（{ENGINE_LABELS.get(st["engine"], st["engine"])}）…')
            try:
                proc.terminate()
                proc.wait(timeout=15)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass

        # 3. Ensure no stray g2e_* process remains on this PCI bus
        stray = _find_pids_on_pci(pci)
        for pid in stray:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        if stray:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and _find_pids_on_pci(pci):
                time.sleep(0.5)
            for pid in _find_pids_on_pci(pci):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            time.sleep(1.0)

        with self._meta_lock:
            st['engine'] = None
            st['port'] = None
            st['proc'] = None
            st['started_at'] = 0.0

    def ensure_engine(
        self,
        engine: str,
        card_id: str,
        report: Optional[Callable[[str], None]] = None,
        timeout_s: float = 180.0,
    ) -> str:
        """Ensure `engine` is running and healthy on `card_id`. Returns base_url (`http://127.0.0.1:<port>/v1`)."""
        if card_id not in CARDS:
            card_id = self.choose_card(engine, 'auto', {})

        port = CARDS[card_id]['ports'][engine]
        label = CARDS[card_id]['label']
        eng_label = ENGINE_LABELS.get(engine, engine)

        with self._card_locks[card_id]:
            # Fast path: already healthy on this card & port!
            if _probe_port(port, timeout=1.5):
                with self._meta_lock:
                    self._state[card_id]['engine'] = engine
                    self._state[card_id]['port'] = port
                return f'http://127.0.0.1:{port}/v1'

            # Switch: stop whatever is currently occupying this card
            self._stop_card_locked(card_id, report=report)

            # Spawn new engine
            cmd, env = _build_command(engine, card_id, port)
            log_path = LOG_DIR / f'{card_id}_{engine}.log'
            if report:
                report(f'正在自动在 {label}（{CARDS[card_id]["pci"]}）启动 {eng_label}，首次加载约 15–30 秒…')

            log_file = open(log_path, 'ab')
            proc = subprocess.Popen(
                cmd,
                cwd=GAUDIINFER_DIR,
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                preexec_fn=_demote_to_leonardo,
                start_new_session=True,
            )
            log_file.close()

            with self._meta_lock:
                self._state[card_id].update(engine=engine, port=port, proc=proc, started_at=time.time())

            deadline = time.monotonic() + timeout_s
            last_report = time.monotonic()
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    tail = ''
                    try:
                        tail = log_path.read_text(errors='replace')[-600:]
                    except Exception:
                        pass
                    with self._meta_lock:
                        self._state[card_id].update(engine=None, port=None, proc=None)
                    raise RuntimeError(f'{label} 启动 {eng_label} 失败（退出码 {proc.returncode}）：{tail}')
                if _probe_port(port, timeout=1.5):
                    if report:
                        report(f'{label} 已就绪：{eng_label}（:{port}）')
                    return f'http://127.0.0.1:{port}/v1'
                if report and time.monotonic() - last_report >= 5.0:
                    elapsed = int(time.monotonic() - (deadline - timeout_s))
                    report(f'正在加载 {eng_label} 到 {label} 显存…（已等待 {elapsed}s）')
                    last_report = time.monotonic()
                time.sleep(1.5)

            self._stop_card_locked(card_id)
            raise TimeoutError(f'{label} 启动 {eng_label} 超过 {int(timeout_s)} 秒未就绪，请检查 {log_path}')

    def set_busy(self, card_id: str, busy: bool):
        if card_id in self._state:
            with self._meta_lock:
                self._state[card_id]['busy'] = busy

    def stop_card(self, card_id: str):
        if card_id not in CARDS:
            raise ValueError(f'未知显卡: {card_id}')
        with self._card_locks[card_id]:
            self._stop_card_locked(card_id)

    def stop_all(self):
        for cid in CARDS:
            self.stop_card(cid)

    def status(self) -> list[dict]:
        out = []
        for cid, cfg in CARDS.items():
            # Refresh live health quickly
            cur_eng = self._state[cid]['engine']
            cur_port = self._state[cid]['port']
            alive = False
            if cur_port and _probe_port(cur_port, timeout=0.6):
                alive = True
            else:
                # Check if another known port is alive externally
                for eng, p in cfg['ports'].items():
                    if _probe_port(p, timeout=0.5):
                        cur_eng, cur_port, alive = eng, p, True
                        with self._meta_lock:
                            self._state[cid]['engine'] = eng
                            self._state[cid]['port'] = p
                        break
                if not alive:
                    cur_eng, cur_port = None, None
            out.append({
                'card': cid,
                'label': cfg['label'],
                'pci': cfg['pci'],
                'engine': cur_eng,
                'engine_label': ENGINE_LABELS.get(cur_eng, '空闲（按需自动启动）') if cur_eng else '空闲（按需自动启动）',
                'port': cur_port,
                'busy': bool(self._state[cid]['busy']),
            })
        return out


manager = GaudiEngineManager()
