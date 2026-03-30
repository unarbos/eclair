"""
Eclair SN66 — Dashboard API

FastAPI backend serving subnet data: metagraph, scores, commitments, price.
Follows the distil pattern: caching, background refresh, disk persistence.
"""
import os
import json
import time
import threading
import subprocess
import traceback
import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

logger = logging.getLogger("eclair.api")

app = FastAPI(title="Eclair SN66 — Video Generation Subnet API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

NETUID = int(os.environ.get("NETUID", "66"))
NETWORK = os.environ.get("NETWORK", "finney")
CACHE_TTL = 60  # seconds
TMC_KEY = os.environ.get("TMC_API_KEY", "")
TMC_BASE = "https://api.taomarketcap.com"

STATE_DIR = Path(os.environ.get("STATE_DIR", "state"))
DISK_CACHE_DIR = STATE_DIR / "api_cache"
DISK_CACHE_DIR.mkdir(parents=True, exist_ok=True)


# ── Cache Layer ───────────────────────────────────────────────────────────────

_mem: dict = {}
_refreshing: set = set()


def _disk_read(name: str):
    path = DISK_CACHE_DIR / f"{name.replace('/', '__')}.json"
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return None


def _disk_write(name: str, data):
    path = DISK_CACHE_DIR / f"{name.replace('/', '__')}.json"
    path.write_text(json.dumps(data))


def _get_cached(name: str, ttl: int):
    now = time.time()
    mc = _mem.get(name, {"data": None, "ts": 0})
    if mc["data"] and now - mc["ts"] < ttl:
        return mc["data"]
    disk = _disk_read(name)
    if disk and now - disk.get("_ts", 0) < ttl:
        _mem[name] = {"data": disk, "ts": disk.get("_ts", 0)}
        return disk
    return None


def _set_cached(name: str, data: dict):
    now = time.time()
    data["_ts"] = now
    _mem[name] = {"data": data, "ts": now}
    _disk_write(name, data)


def _get_stale(name: str):
    mc = _mem.get(name, {"data": None, "ts": 0})
    if mc["data"]:
        return mc["data"]
    return _disk_read(name)


def _bg_refresh(name: str, fn):
    if name in _refreshing:
        return
    def _do():
        try:
            _refreshing.add(name)
            result = fn()
            if result:
                _set_cached(name, result)
        except Exception as e:
            logger.warning(f"bg_refresh {name}: {e}")
        finally:
            _refreshing.discard(name)
    threading.Thread(target=_do, daemon=True).start()


# ── Fetchers ──────────────────────────────────────────────────────────────────

def _fetch_metagraph():
    """Fetch metagraph via subprocess (avoids loading bittensor in API process)."""
    script = f"""
import bittensor as bt, json
sub = bt.Subtensor(network="{NETWORK}")
meta = sub.metagraph({NETUID})
block = sub.block
neurons = []
for uid in range(meta.n):
    neurons.append({{
        "uid": uid,
        "hotkey": str(meta.hotkeys[uid]),
        "coldkey": str(meta.coldkeys[uid]),
        "stake": float(meta.S[uid]),
        "trust": float(meta.T[uid]),
        "consensus": float(meta.C[uid]),
        "incentive": float(meta.I[uid]),
        "emission": float(meta.E[uid]),
        "dividends": float(meta.D[uid]),
        "is_validator": float(meta.S[uid]) > 1000,
    }})
print(json.dumps({{"netuid": {NETUID}, "block": int(block), "n": int(meta.n), "neurons": neurons}}))
"""
    result = subprocess.run(
        ["python3", "-c", script],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(f"metagraph fetch failed: {result.stderr[-500:]}")
    data = json.loads(result.stdout)
    data["timestamp"] = time.time()
    return data


def _fetch_commitments():
    """Fetch on-chain commitments via subprocess."""
    script = f"""
import bittensor as bt, json
sub = bt.Subtensor(network="{NETWORK}")
revealed = sub.get_all_revealed_commitments({NETUID})
commits = {{}}
for hotkey, entries in revealed.items():
    if entries:
        block, data_str = entries[0]
        try:
            parsed = json.loads(data_str)
            commits[str(hotkey)] = {{"block": block, **parsed}}
        except Exception:
            commits[str(hotkey)] = {{"block": block, "raw": str(data_str)}}
print(json.dumps({{"commitments": commits, "count": len(commits)}}))
"""
    result = subprocess.run(
        ["python3", "-c", script],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(f"commitments fetch failed: {result.stderr[-500:]}")
    return json.loads(result.stdout)


def _fetch_price():
    """Fetch price data from TaoMarketCap."""
    import requests as req

    data = req.get(
        f"{TMC_BASE}/public/v1/subnets/table/",
        headers={"Authorization": TMC_KEY} if TMC_KEY else {},
        timeout=10,
    ).json()
    sn = next((item for item in data if item.get("subnet") == NETUID), None)
    if not sn:
        raise ValueError(f"Subnet {NETUID} not found")

    alpha_price_tao = sn.get("price", 0)
    try:
        r = req.get(
            "https://api.coingecko.com/api/v3/simple/price?ids=bittensor&vs_currencies=usd",
            timeout=5,
        )
        tao_usd = r.json().get("bittensor", {}).get("usd", 0)
    except Exception:
        tao_usd = (_get_stale("price") or {}).get("tao_usd", 0)

    return {
        "alpha_price_tao": round(alpha_price_tao, 6),
        "alpha_price_usd": round(alpha_price_tao * tao_usd, 4),
        "tao_usd": round(tao_usd, 2),
        "alpha_in_pool": round(sn.get("alpha_liquidity", 0) / 1e9, 2),
        "tao_in_pool": round(sn.get("tao_liquidity", 0) / 1e9, 2),
        "marketcap_tao": round(sn.get("marketcap", 0), 2),
        "emission_pct": round(sn.get("emission", 0), 4),
        "miners_tao_per_day": round(sn.get("miners_tao_per_day", 0) or 0, 4),
        "timestamp": time.time(),
    }


# ── Endpoints ─────────────────────────────────────────────────────────────────

@app.get("/")
def root():
    return {
        "name": f"Eclair — Subnet {NETUID} API",
        "description": "Image-to-Video Generation Subnet on Bittensor",
        "github": "https://github.com/unarbos/eclair",
        "endpoints": {
            "/api/metagraph": "Full subnet metagraph",
            "/api/commitments": "Miner chute commitments",
            "/api/scores": "Current win rates and sample counts",
            "/api/price": "Token price and emission data",
            "/api/samples": "Recent evaluation samples",
            "/api/history": "Score history over time",
            "/api/eval-progress": "Live evaluation progress",
            "/api/health": "Service health check",
        },
    }


@app.get("/api/metagraph")
def get_metagraph():
    cached = _get_cached("metagraph", CACHE_TTL)
    if cached:
        return cached
    stale = _get_stale("metagraph")
    if stale:
        _bg_refresh("metagraph", _fetch_metagraph)
        return stale
    try:
        result = _fetch_metagraph()
        _set_cached("metagraph", result)
        return result
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/commitments")
def get_commitments():
    cached = _get_cached("commitments", CACHE_TTL)
    if cached:
        return cached
    stale = _get_stale("commitments")
    if stale:
        _bg_refresh("commitments", _fetch_commitments)
        return stale
    try:
        result = _fetch_commitments()
        _set_cached("commitments", result)
        return result
    except Exception as e:
        return {"commitments": {}, "count": 0, "error": str(e)}


@app.get("/api/scores")
def get_scores():
    result = {"scores": {}, "disqualified": {}}
    scores_path = STATE_DIR / "scores.json"
    if scores_path.exists():
        try:
            result["scores"] = json.loads(scores_path.read_text())
        except Exception:
            pass
    dq_path = STATE_DIR / "disqualified.json"
    if dq_path.exists():
        try:
            result["disqualified"] = json.loads(dq_path.read_text())
        except Exception:
            pass
    return result


@app.get("/api/price")
def get_price():
    cached = _get_cached("price", 30)
    if cached:
        return cached
    stale = _get_stale("price")
    if stale:
        _bg_refresh("price", _fetch_price)
        return stale
    try:
        result = _fetch_price()
        _set_cached("price", result)
        return result
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/samples")
def get_samples():
    """Return recent evaluation samples metadata."""
    samples = []
    # List sample directories from state
    samples_dir = STATE_DIR / "samples"
    if samples_dir.exists():
        for entry in sorted(samples_dir.iterdir(), reverse=True)[:20]:
            meta_path = entry / "metadata.json"
            if meta_path.exists():
                try:
                    samples.append(json.loads(meta_path.read_text()))
                except Exception:
                    pass
    return {"samples": samples, "count": len(samples)}


@app.get("/api/history")
def get_history():
    path = STATE_DIR / "score_history.json"
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return []


@app.get("/api/eval-progress")
def get_eval_progress():
    path = STATE_DIR / "eval_progress.json"
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return {"active": False}


@app.get("/api/announcement")
def get_announcement():
    path = STATE_DIR / "announcement.json"
    if path.exists():
        try:
            ann = json.loads(path.read_text())
            if not ann.get("posted", True):
                return ann
        except Exception:
            pass
    return {"type": None}


@app.post("/api/announcement/claim")
def claim_announcement():
    path = STATE_DIR / "announcement.json"
    if path.exists():
        try:
            ann = json.loads(path.read_text())
            if not ann.get("posted", True):
                ann["posted"] = True
                path.write_text(json.dumps(ann, indent=2))
                return ann
        except Exception:
            pass
    return {"type": None}


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "netuid": NETUID,
        "network": NETWORK,
        "caches": {
            "metagraph": _get_stale("metagraph") is not None,
            "commitments": _get_stale("commitments") is not None,
            "price": _get_stale("price") is not None,
        },
    }


@app.on_event("startup")
def prime_caches():
    _bg_refresh("metagraph", _fetch_metagraph)
    _bg_refresh("commitments", _fetch_commitments)
    _bg_refresh("price", _fetch_price)
