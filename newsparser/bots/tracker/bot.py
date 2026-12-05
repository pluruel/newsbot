import logging
import subprocess

from newsparser.bots import Bot, TelegramMatch, Context
from newsparser.bot.tracker import run_tracker, run_youtube
from newsparser.gemini import GeminiError, find_youtube_url
from newsparser.store import sessions

logger = logging.getLogger(__name__)


async def run(ctx: Context) -> None:
    if ctx.message is None:
        return

    text = ctx.message.text.strip()
    chat_id = str(ctx.message.chat_id)

    if text == "/rebuild":
        await ctx.telegram.send("🔨 이미지 빌드 시작. 잠시 후 재연결됩니다.")
        _docker_rebuild()
        return

    link = find_youtube_url(text)
    if link is not None:
        url, instruction = link
        try:
            answer = await ctx.run_in_thread(
                run_youtube, chat_id=chat_id, query=text,
                url=url, instruction=instruction,
            )
        except GeminiError as exc:
            # No fallback to the tracker: Claude cannot watch the video, so a
            # Claude answer here would be about the link, not its contents.
            logger.warning("youtube summary failed (%s): %s", url, exc)
            answer = f"유튜브 분석에 실패했습니다.\n\n{exc}"
        await ctx.telegram.send(answer)
        return

    replied = ctx.message.reply_to_message
    answer = await ctx.run_in_thread(
        run_tracker, chat_id=chat_id, query=text,
        telegram_message_id=ctx.message.message_id,
        reply_to_telegram_id=replied.message_id if replied else None,
        reply_to_text=replied.text if replied else None,
    )
    sent_id = await ctx.telegram.send(answer)
    session = sessions.for_telegram(chat_id, ctx.message.message_id)
    if sent_id is not None and session is not None:
        sessions.map_telegram(chat_id, sent_id, session["id"])


def _docker_rebuild() -> None:
    # start_new_session=True ensures the build survives this container being replaced
    subprocess.Popen(
        ["docker", "compose", "up", "-d", "--build", "dispatcher"],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


BOT = Bot(
    name="tracker",
    triggers=[TelegramMatch(r".*")],
    run=run,
)
