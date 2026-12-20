from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles

from app.config_loader import load_app_config
from bot.telegram_handler import handle_telegram_update

app = FastAPI(title="YT-Insta Video Pipeline Webhook")

work_dir = Path("work")
work_dir.mkdir(parents=True, exist_ok=True)
app.mount("/work", StaticFiles(directory=str(work_dir)), name="work")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/webhook")
async def telegram_webhook(request: Request) -> dict[str, Any]:
    payload = await request.json()
    cfg = load_app_config()
    result = await handle_telegram_update(payload, config=cfg)
    return {"ok": True, "result": result}