"""
dashboard/backend.py  —  AlphaZero Capital
═══════════════════════════════════════════
FastAPI dashboard backend.
"""

from __future__ import annotations
import os, re, json, logging, math, threading, asyncio, webbrowser, time, ssl, urllib.request
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, Optional, List

logger = logging.getLogger("DashboardBackend")

# ── Safe imports ──────────────────────────────────────────────────────────────
try:
    from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Request
    from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, Response
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.staticfiles import StaticFiles
    import uvicorn
    FASTAPI_OK = True
except ImportError:
    FASTAPI_OK = False
    logger.warning("fastapi/uvicorn not installed — pip install fastapi uvicorn")


try:
    from src.data.market_data import is_market_open, next_market_open
    from src.data.universe import get_nifty500_symbols
except ImportError:
    def is_market_open():    return False
    def next_market_open():  return datetime.now()
    def get_nifty500_symbols(): return []

try:
    from src.infra.ops import get_health_status
except ImportError:
    def get_health_status(**kwargs): return {"healthy": True, "timestamp": datetime.now().isoformat()}

# ── Constants ─────────────────────────────────────────────────────────────────
_ROOT    = Path(__file__).resolve().parents[1]
_LOG_DIR = _ROOT / "logs"
_HTML    = _ROOT / "dashboard" / "alphazero_v5.html"
_STATIC_DIR = _ROOT / "dashboard" / "static"
_FRONTEND_DIST = _ROOT / "dashboard" / "frontend" / "dist"
_FRONTEND_INDEX = _FRONTEND_DIST / "index.html"
_FRONTEND_ASSETS = _FRONTEND_DIST / "assets"

# ── JSON Safety ───────────────────────────────────────────────────────────────
class _SafeEncoder(json.JSONEncoder):
    def default(self, obj):
        try:
            import numpy as np
            if isinstance(obj, (np.integer,)): return int(obj)
            if isinstance(obj, (np.floating,)):
                v = float(obj)
                return None if math.isnan(v) or math.isinf(v) else v
            if isinstance(obj, np.ndarray): return obj.tolist()
        except ImportError: pass
        if isinstance(obj, datetime): return obj.isoformat()
        if isinstance(obj, set): return list(obj)
        return None

def _safe_json_dumps(obj) -> str:
    try: return json.dumps(obj, cls=_SafeEncoder)
    except Exception: return json.dumps({"type": "error", "msg": "serialization_error"})

def _load_json(filename: str, default=None):
    try:
        fpath = _LOG_DIR / filename
        if fpath.exists():
            with open(fpath, encoding="utf-8") as f: return json.load(f)
    except Exception: pass
    return default if default is not None else {}

# ── App Creation ──────────────────────────────────────────────────────────────
def create_app(agents: Dict = None, data_fetcher=None, event_bus=None) -> Any:
    if not FASTAPI_OK:
        logger.error("FastAPI not available — dashboard disabled")
        return None

    _agents_ref = agents or {}
    _data_fetcher_ref = data_fetcher
    _event_bus_ref = event_bus
    _ws_clients = set()
    _ws_clients_lock = threading.Lock()

    def broadcast_ws(payload):
        with _ws_clients_lock:
            clients = tuple(_ws_clients)
        for loop, queue in clients:
            if loop.is_running():
                asyncio.run_coroutine_threadsafe(queue.put(payload), loop)

    if _event_bus_ref:
        try:
            from src.event_bus.event_bus import EventType

            for event_type in EventType:
                if event_type == EventType.STATE_UPDATED:
                    _event_bus_ref.subscribe(event_type, lambda event: broadcast_ws(event.payload))
                else:
                    _event_bus_ref.subscribe(
                        event_type,
                        lambda event: broadcast_ws({"_dashboard_event": event.to_dict()}),
                    )
        except Exception:
            logger.exception("Unable to subscribe dashboard WebSocket to backend events")

    app = FastAPI(title="AlphaZero Capital Dashboard", version="4.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:8001",
            "http://127.0.0.1:8001",
            "http://localhost:3000",   # Vite dev server
            "http://127.0.0.1:3000",
            "http://localhost:8000",   # legacy / alternate port
            "http://127.0.0.1:8000",
        ],
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
        allow_credentials=False,
    )

    # ── Mount Static Files ────────────────────────────────────────────────────
    if _STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    else:
        logger.warning(f"Static directory not found: {_STATIC_DIR}")
    if _FRONTEND_ASSETS.exists():
        app.mount("/assets", StaticFiles(directory=str(_FRONTEND_ASSETS)), name="frontend-assets")


    # ── Routes ────────────────────────────────────────────────────────────────
    @app.get("/", response_class=HTMLResponse)
    async def root():
        if _FRONTEND_INDEX.exists():
            return FileResponse(_FRONTEND_INDEX)
        if _HTML.exists():
            try:
                return HTMLResponse(content=_HTML.read_text(encoding="utf-8"))
            except UnicodeDecodeError:
                return HTMLResponse(content=_HTML.read_bytes().decode("utf-8", errors="replace"))
        return HTMLResponse(content="<h1>AlphaZero Capital</h1><p>Dashboard HTML not found.</p>")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        return Response(status_code=204)

    @app.get("/api/status")
    async def status():
        from dotenv import load_dotenv
        load_dotenv()
        market_hours_active = is_market_open()
        next_open_estimate = next_market_open().isoformat()
        agent_statuses = {}
        for name, agent in _agents_ref.items():
            try:
                agent_statuses[name] = {
                    "alive": bool(getattr(agent, 'is_active', True)),
                    "status": getattr(agent, 'status', 'running'),
                    "activity": getattr(agent, 'last_activity', 'Running'),
                }
            except Exception: agent_statuses[name] = {"alive": False, "status": "error"}
        return JSONResponse({
            "market_open": None,
            "market_hours_active": market_hours_active,
            "market_calendar_verified": False,
            "market_session_status": "UNVERIFIED",
            "next_open": None,
            "next_open_estimate": next_open_estimate,
            "mode": os.getenv('MODE', 'PAPER'),
            "initial_capital": float(os.getenv('INITIAL_CAPITAL', '1000000')),
            "dashboard_auth_required": bool(os.getenv("DASHBOARD_SECRET")),
            "engine_connected": bool(_agents_ref),
            "agents": agent_statuses,
            "timestamp": datetime.now().isoformat(),
        })

    @app.get("/api/portfolio")
    async def portfolio(): return JSONResponse(_load_json("status.json", {"positions": {}, "pnl": 0}))

    @app.get("/api/universe")
    async def universe():
        symbols = get_nifty500_symbols()
        # Return identifiers and sector metadata; prices come from live quotes/candles.
        from src.data.universe import get_sector
        universe_data = []
        for s in symbols[:100]: # Limit to top 100 for dashboard performance
            universe_data.append({
                "s": s,
                "n": s.replace("-", " ").title(),
                "sec": get_sector(s),
            })
        return JSONResponse(universe_data)

    @app.get("/api/signals")
    async def signals(): return JSONResponse(_load_json("signals.json", []))

    @app.get("/api/candidates")
    async def candidates(): return JSONResponse(_load_json("candidates.json", []))

    @app.get("/api/watchlist")
    async def get_watchlist():
        wl_path = _ROOT / "config" / "dynamic_watchlist.json"
        if wl_path.exists():
            try:
                return JSONResponse(json.loads(wl_path.read_text(encoding="utf-8")))
            except Exception:
                pass
        return JSONResponse({})

    @app.post("/api/watchlist")
    async def add_watchlist_symbol(request: Request):
        body = await request.json()
        symbol = str(body.get("symbol", "")).strip().upper().replace(".NS", "")
        sector = str(body.get("sector", "CUSTOM")).strip().upper() or "CUSTOM"
        if not symbol:
            raise HTTPException(status_code=400, detail="symbol is required")
        wl_path = _ROOT / "config" / "dynamic_watchlist.json"
        wl: Dict[str, List[str]] = {}
        if wl_path.exists():
            try:
                wl = json.loads(wl_path.read_text(encoding="utf-8"))
            except Exception:
                wl = {}
        bucket = wl.setdefault(sector, [])
        if symbol not in bucket:
            bucket.append(symbol)
            wl_path.write_text(json.dumps(wl, indent=2), encoding="utf-8")
        return JSONResponse({"ok": True, "symbol": symbol, "sector": sector, "watchlist": wl})

    @app.delete("/api/watchlist/{symbol}")
    async def remove_watchlist_symbol(symbol: str):
        sym = symbol.strip().upper().replace(".NS", "")
        wl_path = _ROOT / "config" / "dynamic_watchlist.json"
        wl: Dict[str, List[str]] = {}
        if wl_path.exists():
            try:
                wl = json.loads(wl_path.read_text(encoding="utf-8"))
            except Exception:
                wl = {}
        changed = False
        for sec in list(wl.keys()):
            if sym in wl[sec]:
                wl[sec] = [s for s in wl[sec] if s != sym]
                changed = True
        if changed:
            wl_path.write_text(json.dumps(wl, indent=2), encoding="utf-8")
        return JSONResponse({"ok": True, "removed": changed, "symbol": sym, "watchlist": wl})

    @app.get("/api/sources")
    async def sources():
        return JSONResponse([
            {"id": "upstox", "name": "Upstox", "status": "LIVE" if (
                os.getenv("UPSTOX_ACCESS_TOKEN")
                or (os.getenv("UPSTOX_API_KEY") and os.getenv("UPSTOX_API_SECRET"))
            ) else "OFFLINE", "icon": "🚀"},
            {"id": "openalgo", "name": "OpenAlgo", "status": "LIVE" if os.getenv("OPENALGO_API_KEY") or os.getenv("OPENALGO_KEY") else "OFFLINE", "icon": "⚡"},
            {"id": "yfinance", "name": "Yahoo Finance", "status": "LIVE", "icon": "📊"},
            {"id": "nse", "name": "NSE Direct", "status": "LIVE" if os.getenv("NSE_DIRECT_ENABLED", "true").lower() == "true" else "OFFLINE", "icon": "🏛️"},
            {"id": "stooq", "name": "Stooq", "status": "LIVE" if os.getenv("STOOQ_ENABLED", "true").lower() == "true" else "OFFLINE", "icon": "📉"},
            {"id": "twelvedata", "name": "Twelve Data", "status": "LIVE" if os.getenv("TWELVE_DATA_KEY") else "OFFLINE", "icon": "🌐"},
            {"id": "finnhub", "name": "Finnhub", "status": "LIVE" if os.getenv("FINNHUB_KEY") else "OFFLINE", "icon": "📰"},
            {"id": "alphavantage", "name": "Alpha Vantage", "status": "LIVE" if os.getenv("ALPHA_VANTAGE_KEY") else "OFFLINE", "icon": "📈"},
        ])
        
    @app.get("/api/strategies")
    async def strategies():
        guardian = _agents_ref.get('GUARDIAN')
        if guardian and hasattr(guardian, 'get_strategy_stats'):
            return JSONResponse(guardian.get_strategy_stats())
        return JSONResponse({})

    @app.post("/api/chat")
    async def chat_endpoint(request: Request):
        """Phase 7: Interactive Chatbot & Tool-calling API endpoint."""
        try:
            body = await request.json()
            message = body.get("message", "").strip()
            if not message:
                return JSONResponse({"status": "error", "error": "Message is required"}, status_code=400)

            from src.interfaces.trading_chatbot import TradingChatbot
            chatbot = TradingChatbot(agents=_agents_ref, event_bus=_event_bus_ref)
            result = chatbot.chat(message)
            return JSONResponse(result)
        except Exception as e:
            logger.error(f"Chat endpoint error: {e}")
            return JSONResponse({"status": "error", "error": str(e)}, status_code=500)

    @app.get("/evaluation/stats")
    async def evaluation_stats():
        if _agents_ref.get('LENS'):
            summary = dict(_agents_ref['LENS'].get_performance_summary() or {})
            ev = summary.get("evaluator_stats") or {}
            by_regime: Dict[str, Dict[str, Any]] = {}
            if hasattr(_agents_ref['LENS'], 'evaluator'):
                try:
                    for agent in (_agents_ref['LENS'].evaluator.get_agent_scores() or []):
                        for reg, vals in (agent.get("regime_accuracy") or {}).items():
                            bucket = by_regime.setdefault(reg, {"wins": 0, "total": 0})
                            bucket["wins"] += int(vals.get("wins", 0))
                            bucket["total"] += int(vals.get("total", 0))
                except Exception:
                    pass
            summary.setdefault("total_evaluated", ev.get("total_evaluated", 0))
            summary.setdefault("wins", ev.get("wins", 0))
            summary.setdefault("losses", ev.get("losses", 0))
            summary.setdefault("total_points", ev.get("total_points", 0.0))
            summary.setdefault("avg_pnl_pct", ev.get("avg_pnl_pct", 0.0))
            summary.setdefault("pending", ev.get("pending", 0))
            if summary.get("win_rate", 0) == 0 and ev.get("win_rate", 0):
                summary["win_rate"] = ev["win_rate"]
            summary.setdefault("by_regime", by_regime)
            return JSONResponse(summary)
        return JSONResponse({
            "win_rate": 0,
            "total_evaluated": 0,
            "wins": 0,
            "losses": 0,
            "total_points": 0,
            "by_regime": {},
        })

    @app.get("/evaluation/history")
    async def evaluation_history(limit: int = 30):
        if _agents_ref.get('LENS') and hasattr(_agents_ref['LENS'], 'evaluator'):
            history = _agents_ref['LENS'].evaluator.get_signal_history(limit=limit)
            return JSONResponse(history)
        return JSONResponse([])

    @app.get("/evaluation/agents")
    async def evaluation_agents():
        if _agents_ref.get('LENS') and hasattr(_agents_ref['LENS'], 'evaluator'):
            return JSONResponse(_agents_ref['LENS'].evaluator.get_agent_scores())
        return JSONResponse({})

    @app.get("/candles/{symbol}")
    async def get_candles(symbol: str):
        symbol = re.sub(r'[^A-Za-z0-9_.-]', '', symbol).upper()
        if _data_fetcher_ref and symbol:
            try:
                candles = _data_fetcher_ref.get_candles(symbol, period="5d", interval="15m")
                return JSONResponse({"symbol": symbol, "candles": [c.to_dict() for c in candles]})
            except Exception as e:
                logger.error(f"Error fetching candles for {symbol}: {e}")
        return JSONResponse({"symbol": symbol, "candles": []})

    @app.get("/fundamentals/{symbol}")
    async def get_fundamentals(symbol: str):
        symbol = re.sub(r'[^A-Za-z0-9_.-]', '', symbol).upper()
        if _data_fetcher_ref and symbol:
            try:
                data = _data_fetcher_ref.get_stock_fundamentals(symbol)
                return JSONResponse(data)
            except Exception as e:
                logger.error(f"Error fetching fundamentals for {symbol}: {e}")
        return JSONResponse({})

    @app.get("/health")
    async def health():
        return JSONResponse(get_health_status(agents=_agents_ref, data_fetcher=_data_fetcher_ref))

    @app.post("/api/command")
    async def command(payload: dict):
        from dotenv import load_dotenv
        load_dotenv()
        # Security: require DASHBOARD_SECRET token in every command payload
        _secret = os.getenv("DASHBOARD_SECRET", "")
        if _secret and payload.get("auth_token", "") != _secret:
            raise HTTPException(status_code=403, detail="Unauthorized — invalid auth_token")
        cmd = payload.get("command", "").strip().lower()
        guardian = _agents_ref.get('GUARDIAN')
        if cmd in ("pause", "/pause"): 
            if guardian: guardian.pause()
            return {"result": "Paused"}
        elif cmd in ("resume", "/resume"):
            if guardian: guardian.resume()
            return {"result": "Resumed"}

        if cmd in {"set_qty", "set_sl", "force_sell"} and os.getenv("MODE", "PAPER").upper() == "LIVE":
            raise HTTPException(
                status_code=409,
                detail="Dashboard position edits are disabled in LIVE mode; no broker order was sent.",
            )
            
        from src.risk.active_portfolio import get_active_portfolio
        ap = get_active_portfolio()
        
        # Risk Management Overrides
        if cmd == "set_qty":
            symbol = payload.get("symbol", "").upper()
            qty = payload.get("qty", 0)
            if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
                raise HTTPException(status_code=422, detail="qty must be a positive integer")
            try:
                found = False
                for k in ap.open_positions.keys():
                    if k.startswith(symbol + ":") or k == symbol:
                        parts = k.split(":")
                        s = parts[0]
                        tt = parts[1] if len(parts) > 1 else "SWING"
                        ap.adjust_quantity(s, qty, trade_type=tt)
                        found = True
                        break
                if found: return {"result": f"Quantity for {symbol} updated to {qty}"}
                return {"result": f"{symbol} not found", "error": True}
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except Exception as e:
                return {"result": str(e), "error": True}
                
        elif cmd == "set_sl":
            symbol = payload.get("symbol", "").upper()
            try:
                sl = float(payload.get("sl", 0))
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=422, detail="sl must be a finite positive price") from exc
            if not math.isfinite(sl) or sl <= 0:
                raise HTTPException(status_code=422, detail="sl must be a finite positive price")
            try:
                found = False
                for k in ap.open_positions.keys():
                    if k.startswith(symbol + ":") or k == symbol:
                        # Correctly split key if it contains trade_type (e.g. "RELIANCE:SWING")
                        parts = k.split(":")
                        s = parts[0]
                        tt = parts[1] if len(parts) > 1 else "SWING"
                        ap.adjust_stop_loss(s, sl, trade_type=tt)
                        found = True
                        break
                if found: return {"result": f"SL for {symbol} updated to {sl}"}
                return {"result": f"{symbol} not found", "error": True}
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except Exception as e:
                return {"result": str(e), "error": True}
                
        elif cmd == "force_sell":
            symbol = payload.get("symbol", "").upper()
            try:
                found = False
                for k in list(ap.open_positions.keys()):
                    if k.startswith(symbol + ":") or k == symbol:
                        pos = ap.open_positions[k]
                        # Get current_price from position or fallback to entry_price
                        current_price = float(
                            pos.get("current_price") or
                            pos.get("ltp") or
                            pos.get("entry_price") or
                            0.0
                        )
                        ap.force_close(symbol, current_price, reason="Manual Force Close via Dashboard")
                        found = True
                        break
                if found: return {"result": f"{symbol} forcefully closed"}
                return {"result": f"{symbol} not found", "error": True}
            except Exception as e:
                return {"result": str(e), "error": True}

        return {"result": "Unknown command"}

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        await websocket.accept()
        loop = asyncio.get_running_loop()
        update_queue = asyncio.Queue()
        client = (loop, update_queue)
        with _ws_clients_lock:
            _ws_clients.add(client)

        # Push an initial state so frontend displays immediately
        update_queue.put_nowait(None)

        try:
            while True:
                try:
                    receive_task = asyncio.create_task(websocket.receive_text())
                    update_task  = asyncio.create_task(update_queue.get())
                    
                    done, pending = await asyncio.wait(
                        [receive_task, update_task],
                        return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in pending:
                        task.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                    
                    if receive_task in done:
                        receive_task.result()
                    if update_task in done:
                        event_payload = update_task.result()

                        if event_payload and "_dashboard_event" in event_payload:
                            await websocket.send_text(_safe_json_dumps({
                                "type": "event",
                                "event": event_payload["_dashboard_event"],
                            }))
                            continue
                        
                        if event_payload is None:
                            status_data = _load_json("status.json", {})
                            signals_data = _load_json("signals.json", [])
                            agent_statuses = {}
                            for name, agent in list(_agents_ref.items()):
                                try:
                                    agent_statuses[name] = {
                                        "alive": bool(getattr(agent, 'is_active', True)),
                                        "kpi": float(getattr(agent, 'kpi', 0.72)),
                                        "activity": str(getattr(agent, 'last_activity', 'Running')),
                                    }
                                except Exception: pass
                        else:
                            status_data = event_payload.get("status", {})
                            signals_data = event_payload.get("signals", [])
                            agent_statuses = event_payload.get("agents", {})
                            
                        ws_payload = {
                            "type": "status",
                            "system": {
                                "status": "RUNNING" if _agents_ref else "DASHBOARD_ONLY",
                                "engine_connected": bool(_agents_ref),
                                "market_calendar_verified": False,
                                "market_session_status": "UNVERIFIED",
                                "mode": os.getenv('MODE', 'PAPER'),
                                "initial_capital": float(os.getenv('INITIAL_CAPITAL', '1000000')),
                                "dashboard_auth_required": bool(os.getenv("DASHBOARD_SECRET")),
                                "timestamp": datetime.now().isoformat(), "agents": agent_statuses,
                            },
                            "regime": status_data.get("regime", "NEUTRAL"),
                            "sentiment": status_data.get("sentiment", 0.5),
                            "positions": list(status_data.get("positions", {}).values()) if isinstance(status_data.get("positions"), dict) else status_data.get("positions", []),
                            "picks": status_data.get("picks", []),
                            "candidates": status_data.get("candidates", []),
                            "macro": status_data.get("macro", {}),
                            "macro_status": status_data.get("macro_status", "LIVE"),
                            "intel": status_data.get("intel", {}),
                            "signals": signals_data,
                            "apData": status_data,
                            "indices": status_data.get("indices", {}),
                            "news": status_data.get("news", []),
                            "evalStats": status_data.get("eval_stats", {}),
                            "agent_kpi": status_data.get("agent_kpis", {}),
                            "agent_scores": status_data.get("agent_scores", {}),
                            "quotes": status_data.get("quotes", {}),
                            "karma": status_data.get("karma", {}),
                        }
                        await websocket.send_text(_safe_json_dumps(ws_payload))
                        
                    elif receive_task in done:
                        _ = receive_task.result()
                        update_task.cancel()
                        
                except WebSocketDisconnect:
                    break
                except Exception as e:
                    logger.debug(f"WS loop item error: {e}")
                    break
        finally:
            with _ws_clients_lock:
                _ws_clients.discard(client)
            try:
                await websocket.close()
            except Exception:
                pass

    return app

def run_dashboard(port: int = 8000, agents: Dict = None, data_fetcher=None, event_bus=None):
    app_instance = create_app(agents, data_fetcher, event_bus)
    if app_instance:
        # Bind to 127.0.0.1 only — prevents LAN/network exposure
        uvicorn.run(app_instance, host="127.0.0.1", port=port, log_level="warning")

# Default instance for direct `uvicorn dashboard.backend:app` execution
app = create_app()
