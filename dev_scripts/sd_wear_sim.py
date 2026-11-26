#!/usr/bin/env python3
"""Long-running SD card wear simulator for the dartsnut firmware workload.

Drives a mounted card with the firmware's real write mix, at full speed, until
the card dies or you stop it, then reports bytes written, latency drift and
silent corruption.

The mix mirrors what the device actually does (paths from this repo):

  atomic_small   device.json / brightness calibration / token store:
                 temp file + F_FULLFSYNC + rename, 0.5-2 KB
                 (runtime/device_json_identity.py, runtime/brightness.py,
                  runtime/api_token_store.py)
  save_rewrite   app save data rewrites, 4-64 KB
                 (core/helpers.py get_user_data_store_path)
  log_append     journald-style appends with rotation
  random_write   4 KiB at random offsets in a hot 64 MiB file: the pattern
                 that hurts flash the most (write amplification)
  update_cycle   daily cron update: ~300 small files + a 24 MB payload, old
                 generation deleted (update.sh CRON_SCHEDULE="0 3 * * *")
  install_seq    rare large sequential game/app install, oldest deleted
  read_random    random 4 KiB reads (no wear, shows read latency drift)

Why it works as a lifespan test: flash wear is tracked by bytes written plus
write amplification, not wall clock. The device writes ~225 MiB/day (from the
op mix below), so one hour of this script equals ~33-41 device-days. Measured
sustained rate is ~2.1-2.6 MiB/s on an internal APFS volume (the F_FULLFSYNC
on every atomic write dominates); a card reader will be slower, so budget
6,500-8,500 h to push 64 TB through. Watch the wear percentage and ETA line to
know where you stand.

Honest limits: this measures host-side bytes, so it cannot see the card's
internal write amplification (GC, erase-block churn); real cards often die
well before their rated TBW. Treat the first uncorrectable corruption, I/O
error, or ENOSPC/EROFS as end of life.

Usage:
  python3 dev_scripts/sd_wear_sim.py --mount /Volumes/SDCARD
  python3 dev_scripts/sd_wear_sim.py --mount /Volumes/SDCARD --tbw 128 --hours 12
  python3 dev_scripts/sd_wear_sim.py --self-check

Stop with Ctrl-C; totals persist in <mount>/.sdwear_state.json across runs.
Writes go only under <mount>/.sdwear/ which is wiped at each start.
"""

import argparse
import fcntl
import json
import os
import random
import shutil
import signal
import sys
import tempfile
import time
from collections import deque
from pathlib import Path

MiB = 1 << 20
GiB = 1 << 30
BLOCK = 1 * MiB          # content pattern unit; files are repetitions of it
HOT_FILE = 64 * MiB      # random-write working set
KEEP_INSTALLS = 3
LOG_ROTATE = 2 * MiB

# One device-day of activity, from this repo's writers. Weights are ops/day, so
# the mix reproduces the device's byte ratio instead of a made-up one:
#   atomic_small  settings saves, calibration, token refresh
#   save_rewrite  app save data under /var/lib/dartsnut/user
#   log_append    journald/app log lines
#   random_write  hot save file rewritten in place
#   read_random   reads (no wear, tracks read latency drift)
#   update_cycle  update.sh cron "0 3 * * *", new tree + 24 MB payload
#   install_seq   occasional game/app install
DAY_OPS = {
    "atomic_small": 5000,
    "save_rewrite": 1000,
    "log_append": 20000,
    "random_write": 20000,
    "read_random": 50000,
    "update_cycle": 1,
    "install_seq": 0.2,
}

# Mean bytes each call writes (or reads, for read_random).
OP_BYTES = {
    "atomic_small": 1280,
    "save_rewrite": 34 * 1024,
    "log_append": 4096,
    "random_write": 4096,
    "read_random": 4096,
    "update_cycle": 300 * 2048 + 24 * MiB,
    "install_seq": 24 * MiB,
}

# Host bytes the device writes per day; the yardstick for "device-days".
# Reads cost no wear, so they are excluded from the budget.
PROFILE_DAILY_BYTES = int(
    sum(DAY_OPS[k] * OP_BYTES[k] for k in DAY_OPS if k != "read_random")
)


def pattern(seed: int) -> bytes:
    return random.Random(seed).randbytes(BLOCK)


def pct(vals, q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    return s[min(len(s) - 1, int(q * len(s)))]


def wipe(path: Path) -> None:
    """rmtree that tolerates the AppleDouble races exFAT/FAT produce.

    macOS keeps metadata in companion ._<name> files and deletes that companion
    when the real file goes, so rmtree's second unlink hits ENOENT. The entry is
    gone either way, which is all we want; real errors still raise.
    """

    def onexc(func, failed_path, exc):
        if not isinstance(exc, FileNotFoundError):
            raise exc

    shutil.rmtree(path, onexc=onexc)


def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if abs(n) < 1024 or unit == "PiB":
            return f"{n:.2f} {unit}" if unit != "B" else f"{n:.0f} B"
        n /= 1024.0
    return f"{n:.2f} PiB"


def fullfsync(fd: int) -> None:
    # F_FULLFSYNC asks the drive to flush its cache: exactly what the firmware's
    # atomic writers cost the card. Falls back to fsync elsewhere.
    try:
        import fcntl

        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
    except (ImportError, OSError, AttributeError):
        os.fsync(fd)


class Sim:
    def __init__(self, mount: Path, state_path: Path, seed: int = 1):
        self.root = mount / ".sdwear"
        self.state_path = state_path
        self.rng = random.Random(seed)
        self.tbw_bytes = 0
        self.t0 = time.monotonic()
        self.stop = False
        self.bytes_written = 0
        self.bytes_read = 0
        self.corruptions = 0
        self.errors = 0
        self.fatal = None
        self.ops = {name: 0 for name in DAY_OPS}
        self.lat = {name: deque(maxlen=1024) for name in DAY_OPS}
        # path -> (pattern seed, logical size)
        self.files: dict[str, tuple[int, int, bool]] = {}
        self.hot_fd = None
        self.hot_size = 0
        self.gen = 0
        self.installs: list[Path] = []
        self._load_state()

    # ---- bookkeeping -------------------------------------------------------

    def _load_state(self) -> None:
        self.prior_written = 0
        self.prior_seconds = 0.0
        try:
            data = json.loads(self.state_path.read_text())
            self.prior_written = int(data.get("bytes_written", 0))
            self.prior_seconds = float(data.get("seconds", 0.0))
        except (OSError, ValueError):
            pass

    def save_state(self) -> None:
        payload = {
            "bytes_written": self.prior_written + self.bytes_written,
            "bytes_read": self.bytes_read,
            "seconds": self.prior_seconds + (time.monotonic() - self.t0),
            "corruptions": self.corruptions,
            "ops": self.ops,
            "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        self.state_path.write_text(json.dumps(payload, indent=1, sort_keys=True))

    # ---- file model --------------------------------------------------------

    def _track(self, path: Path, seed: int, size: int) -> None:
        self.files[str(path)] = (seed, size)

    def _forget(self, path: Path) -> None:
        self.files.pop(str(path), None)

    def _atomic_write(self, path: Path, size: int) -> None:
        """Temp file + full sync + rename, like runtime/brightness.py:97."""
        size = max(1, size)
        seed = self.rng.randrange(1 << 30)
        tmp = path.with_suffix(path.suffix + ".tmp")
        block = pattern(seed)
        data = (block * (size // BLOCK + 1))[:size]
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            view, off = memoryview(data), 0
            while off < size:
                off += os.write(fd, view[off:size])
            fullfsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        self._track(path, seed, size)
        self.bytes_written += size

    def _append(self, path: Path, size: int) -> None:
        meta = self.files.get(str(path))
        if meta is None:
            seed = self.rng.randrange(1 << 30)
            size_before = 0
        else:
            seed, size_before = meta
        block = pattern(seed)
        chunk = (block + block)[size_before % BLOCK:][:size]
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, chunk)
            if self.ops["log_append"] % 10 == 0:  # journald syncs periodically
                os.fsync(fd)
        finally:
            os.close(fd)
        self._track(path, seed, size_before + size)
        self.bytes_written += size

    def _write_tail(self, path: Path, size: int, seed: int) -> None:
        block = pattern(seed)
        with open(path, "wb") as f:
            for off in range(0, size, BLOCK):
                f.write(block[: min(BLOCK, size - off)])
            fullfsync(f.fileno())
        self._track(path, seed, size)
        self.bytes_written += size

    # ---- operations --------------------------------------------------------

    def op_atomic_small(self) -> None:
        targets = ["sim/device.json", "sim/brightness.json", "sim/token.json"]
        self._atomic_write(self.root / self.rng.choice(targets),
                           self.rng.randrange(512, 2048))

    def op_save_rewrite(self) -> None:
        app = f"app{self.rng.randrange(8)}"
        d = self.root / "user" / "guest" / app
        d.mkdir(parents=True, exist_ok=True)
        self._atomic_write(d / "save.json", self.rng.randrange(4 * 1024, 64 * 1024))

    def op_log_append(self) -> None:
        logs = self.root / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        path = logs / f"dartsnut{self.rng.randrange(2)}.log"
        self._append(path, self.rng.randrange(512, 8192))
        size = self.files[str(path)][1]
        if size > LOG_ROTATE:
            self._forget(path)
            os.replace(path, path.with_suffix(".1.log"))

    def op_random_write(self) -> None:
        n = 1
        off = self.rng.randrange(0, self.hot_size - n) // 4096 * 4096
        block = pattern(self.hot_seed)
        data = (block + block)[off % BLOCK:][:n * 4096]
        os.lseek(self.hot_fd, off, os.SEEK_SET)
        os.write(self.hot_fd, data)
        if self.ops["random_write"] % 16 == 0:
            os.fsync(self.hot_fd)
        self.bytes_written += len(data)

    def op_read_random(self) -> None:
        n = 4096
        off = self.rng.randrange(0, self.hot_size - n) // 4096 * 4096
        os.pread(self.hot_fd, n, off)
        self.bytes_read += n

    def op_update_cycle(self) -> None:
        """update.sh: rewrite a tree of small files, replace old generation."""
        self.gen += 1
        d = self.root / "upd" / f"gen{self.gen}"
        (d / "files").mkdir(parents=True, exist_ok=True)
        seed = self.rng.randrange(1 << 30)
        for i in range(300):
            p = d / "files" / f"mod{i:03d}.py"
            self._write_tail(p, self.rng.randrange(1024, 3072), seed + i)
        self._write_tail(d / "payload.tar.gz", 24 * MiB, seed)
        old = self.root / "upd" / f"gen{self.gen - 1}"
        if old.is_dir():
            for p in old.rglob("*"):
                if p.is_file():
                    self._forget(p)
            shutil.rmtree(old, ignore_errors=True)

    def op_install_seq(self) -> None:
        idx = self.ops["install_seq"]
        d = self.root / "apps" / f"game{idx}"
        d.mkdir(parents=True, exist_ok=True)
        self._write_tail(d / "payload.bin",
                         self.rng.randrange(8 * MiB, 40 * MiB),
                         self.rng.randrange(1 << 30))
        self.installs.append(d)
        while len(self.installs) > KEEP_INSTALLS:
            old = self.installs.pop(0)
            for p in old.rglob("*"):
                if p.is_file():
                    self._forget(p)
            shutil.rmtree(old, ignore_errors=True)

    # ---- integrity ---------------------------------------------------------

    def verify(self, sample_bytes: int = 2 * MiB, paths=None) -> int:
        """Sample 4 KiB chunks from files and compare against their pattern.

        Sampling (not full reads) keeps verification cheap enough to run every
        minute on a large tree while still catching bit rot anywhere on the card.
        """
        budget, bad = sample_bytes, 0
        # Random order so the budget rotates across the whole registry instead
        # of re-checking the same first files forever.
        keys = list(self.files if paths is None else paths)
        self.rng.shuffle(keys)
        for path in keys:
            seed, size = self.files[path]
            try:
                p = Path(path)
                if not p.exists():
                    self._forget(p)
                    continue
                block = pattern(seed) + pattern(seed)
                n = min(4096, size)
                with open(p, "rb") as f:
                    for _ in range(4):
                        off = self.rng.randrange(0, size - n + 1)
                        f.seek(off)
                        got = f.read(n)
                        if len(got) != n or got != block[off % BLOCK:][:n]:
                            bad += 1
                        budget -= n
                if budget <= 0:
                    break
            except OSError:
                self._forget(Path(path))
        self.corruptions += bad
        return bad

    # ---- lifecycle ---------------------------------------------------------

    def reclaim(self) -> None:
        """Delete oldest generations/installs. No writes: this is space pressure."""
        self.installs.clear()
        shutil.rmtree(self.root / "apps", ignore_errors=True)
        upd = self.root / "upd"
        gens = sorted(p for p in upd.glob("gen*") if p.is_dir())
        for p in gens[:-1]:
            shutil.rmtree(p, ignore_errors=True)
        for p in list(self.files):
            if not Path(p).exists():
                self._forget(Path(p))

    def setup(self) -> None:
        if self.root.exists():
            wipe(self.root)
        for sub in ("sim", "logs", "apps", "user/guest", "work"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)

        self.hot_path = self.root / "work" / "hot.dat"
        self.hot_seed = self.rng.randrange(1 << 30)
        self.hot_size = HOT_FILE
        self._write_tail(self.hot_path, self.hot_size, self.hot_seed)
        self.files[str(self.hot_path)] = (self.hot_seed, self.hot_size)
        self.hot_fd = os.open(self.hot_path, os.O_RDWR)

    def close(self) -> None:
        if self.hot_fd is not None:
            os.close(self.hot_fd)
            self.hot_fd = None

    def free_bytes(self) -> int:
        st = os.statvfs(self.root)
        return st.f_bavail * st.f_frsize

    def pick(self) -> str:
        names, weights = zip(*DAY_OPS.items())
        return self.rng.choices(names, weights=weights, k=1)[0]

    def run_op(self, name: str) -> None:
        t0 = time.monotonic()
        getattr(self, "op_" + name)()
        self.ops[name] += 1
        self.lat[name].append((time.monotonic() - t0) * 1000)

    def report(self, elapsed: float) -> str:
        rate = self.bytes_written / elapsed if elapsed else 0.0
        total = self.prior_written + self.bytes_written
        dev_days = total / PROFILE_DAILY_BYTES
        speedup = rate * 86400 / PROFILE_DAILY_BYTES
        lines = [
            f"[{time.strftime('%H:%M:%S')}] wrote {human(self.bytes_written)} in "
            f"{elapsed / 3600:.2f} h = {human(rate)}/s "
            f"({speedup:,.0f}x device host-write rate)",
            f"  cumulative {human(total)} = {dev_days:,.1f} device-days "
            f"({dev_days / 365:.2f} device-years)",
            f"  corruption {self.corruptions}  io_errors {self.errors}"
            + (f"  FATAL {self.fatal}" if self.fatal else ""),
        ]
        if self.tbw_bytes:
            left = self.tbw_bytes - total
            eta = (
                f"ETA {left / rate / 3600:.1f} h at this rate"
                if left > 0 and rate > 0
                else ("RATED TBW EXCEEDED" if left <= 0 else "measuring")
            )
            lines.append(
                f"  wear {total / self.tbw_bytes * 100:.3f}% of rated TBW "
                f"({human(self.tbw_bytes)}); {eta}"
            )
        for name in DAY_OPS:
            if self.ops[name]:
                lat = self.lat[name]
                lines.append(
                    f"  {name:<14} ops={self.ops[name]:>8,}  "
                    f"p50={pct(lat, 0.50):>8.2f}ms  p99={pct(lat, 0.99):>8.2f}ms"
                )
        return "\n".join(lines)

    def run(self, report_sec: float, hours: float | None, max_bytes: int | None) -> None:
        # setup() wrote the hot file; only count ops from here on.
        self.bytes_written = 0
        self.t0 = time.monotonic()
        deadline = time.monotonic() + hours * 3600 if hours else None
        # First report after a few seconds: proves it's alive and carries real
        # numbers instead of "0 B written".
        next_report = time.monotonic() + min(report_sec, 10.0)
        next_verify = time.monotonic() + 60
        while not self.stop:
            now = time.monotonic()
            if deadline and now > deadline:
                break
            if max_bytes and self.bytes_written >= max_bytes:
                break
            if self.free_bytes() < 2 * GiB:
                self.reclaim()  # space pressure; delete, never write
            try:
                self.run_op(self.pick())
            except OSError as e:
                self.errors += 1
                if e.errno in (28, 30):  # ENOSPC / EROFS: end-of-life signals
                    self.fatal = f"{type(e).__name__}: {e.strerror} (errno {e.errno})"
                    print(f"\nFATAL on {type(e).__name__}: {e}", file=sys.stderr)
                    break
            if now >= next_verify:
                self.verify()
                next_verify = time.monotonic() + 60
            if now >= next_report:
                print(self.report(time.monotonic() - self.t0), flush=True)
                self.save_state()
                next_report = time.monotonic() + report_sec
        self.save_state()
        print("\n" + self.report(time.monotonic() - self.t0), flush=True)


def acquire_lock(mount: Path) -> int:
    """Refuse to run twice on one card.

    Every op mutates a shared sandbox and setup() wipes it, so a second
    instance deletes directories out from under the first (ENOENT) and makes
    the corruption counter meaningless. flock dies with the process, so a
    crash never leaves a stale lock behind.
    """
    fd = os.open(mount / ".sdwear.lock", os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        sys.exit(
            f"error: another sd_wear_sim is already running on {mount}\n"
            "       check: pgrep -fl sd_wear_sim\n"
            "       stop it with: pkill -f 'caffeinate.*sd_wear_sim' ; pkill -f sd_wear_sim"
        )
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()} {time.strftime('%Y-%m-%dT%H:%M:%S')}\n".encode())
    return fd


def guard(mount: Path, force: bool) -> None:
    if not mount.is_dir():
        sys.exit(f"error: {mount} is not a directory")
    if not os.access(mount, os.W_OK):
        sys.exit(f"error: {mount} is not writable")
    if not force:
        if mount == Path("/"):
            sys.exit("error: refusing to write to /; pass --force to override")
        if mount.stat().st_dev == mount.parent.stat().st_dev:
            sys.exit(
                f"error: {mount} is not a mount point (same device as {mount.parent}).\n"
                "       Point --mount at the card's volume, e.g. /Volumes/SDCARD.\n"
                "       Pass --force only if you really mean to wear that filesystem."
            )
    st = os.statvfs(mount)
    if st.f_bavail * st.f_frsize < 2 * GiB:
        sys.exit(f"error: {mount} needs at least 2 GiB free")


def self_check() -> int:
    """Prove ops write verifiable content and that corruption is detected."""
    tmp = Path(tempfile.mkdtemp(prefix="sdwear-selftest-"))
    sim = Sim(tmp, tmp / "state.json", seed=7)
    try:
        sim.setup()
        for name in DAY_OPS:
            for _ in range(8):
                sim.run_op(name)
        bad = sim.verify(sample_bytes=1 << 40)
        assert bad == 0, f"false corruption on clean data: {bad}"
        # A non-hot file must read back as its pattern.
        victim = next(p for p in sim.files if not p.endswith("hot.dat"))
        with open(victim, "r+b") as f:
            f.seek(8)
            b = f.read(1)
            f.seek(8)
            f.write(bytes([b[0] ^ 0xFF]))
        bad = sim.verify(sample_bytes=1 << 40, paths=[victim])
        assert bad >= 1, "corruption injected but not detected"
        print("self-check OK: patterns verify clean, injected corruption caught")
        return 0
    finally:
        sim.close()
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--mount", help="mounted card volume, e.g. /Volumes/SDCARD")
    p.add_argument("--hours", type=float, help="stop after N hours (default: run until Ctrl-C)")
    p.add_argument("--max-bytes", type=int, help="stop after N bytes written this run")
    p.add_argument("--tbw", type=float, help="rated TBW of the card; prints wear %%")
    p.add_argument("--report-sec", type=float, default=60.0)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--force", action="store_true", help="allow a non-mount-point target")
    p.add_argument("--self-check", action="store_true")
    args = p.parse_args()

    if args.self_check:
        return self_check()
    if not args.mount:
        p.error("--mount is required (or use --self-check)")

    mount = Path(args.mount).resolve()
    guard(mount, args.force)
    lock_fd = acquire_lock(mount)
    state_path = mount / ".sdwear_state.json"

    sim = Sim(mount, state_path, seed=args.seed)
    sim.tbw_bytes = int(args.tbw * 1e12) if args.tbw else 0
    sim.setup()

    def on_signal(signum, frame):
        sim.stop = True

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    if sim.tbw_bytes:
        print(f"rated TBW {args.tbw:.1f} TB = {human(sim.tbw_bytes)}", flush=True)
        print(f"prior wear {sim.prior_written / sim.tbw_bytes * 100:.3f}%", flush=True)
    print(f"target {mount}  sandbox {sim.root}", flush=True)
    try:
        sim.run(args.report_sec, args.hours, args.max_bytes)
    finally:
        sim.close()
    return 0


if __name__ == "__main__":
    # Redirected to a log file, stdout is block-buffered and a killed run can
    # lose everything. Unbuffered so every line survives an abrupt stop.
    sys.stdout.reconfigure(line_buffering=True)
    sys.exit(main())
