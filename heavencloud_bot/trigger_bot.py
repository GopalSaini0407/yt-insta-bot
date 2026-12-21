import os
import httpx
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes

BOT_TOKEN = os.environ["BOT_TOKEN"]
GITHUB_PAT = os.environ["GITHUB_PAT"]
REPO_OWNER = os.environ["REPO_OWNER"]
REPO_NAME = os.environ["REPO_NAME"]
WORKFLOW_FILE = os.environ.get("WORKFLOW_FILE", "run_pipeline.yml")
ALLOWED_CHAT_ID = os.environ.get("ALLOWED_CHAT_ID", "")

async def generate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ALLOWED_CHAT_ID and str(update.effective_chat.id) != ALLOWED_CHAT_ID:
        return
    if not context.args:
        await update.message.reply_text("Usage: /generate <topic> [chapter]")
        return

    chapter = context.args[-1] if len(context.args) > 1 and context.args[-1].startswith("ch") else "ch1"
    topic = " ".join(context.args[:-1]) if chapter != "ch1" else " ".join(context.args)

    url = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/actions/workflows/{WORKFLOW_FILE}/dispatches"
    headers = {
        "Authorization": f"Bearer {GITHUB_PAT}",
        "Accept": "application/vnd.github+json",
    }
    payload = {"ref": "main", "inputs": {"topic": topic, "chapter": chapter}}

    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(url, headers=headers, json=payload)

    if r.status_code in (200, 201, 204):
        await update.message.reply_text(f"Queued: {topic} ({chapter})")
    else:
        await update.message.reply_text(f"Failed ({r.status_code}): {r.text[:200]}")

def main():
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("generate", generate))
    app.run_polling()

if __name__ == "__main__":
    main()