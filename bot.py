"""
NEOBOT — Assistente multiusos para Telegram
Comandos: /start, /ajuda, /piada, /ask, /google, /news e muitos mais (ver /ajuda)
"""

import asyncio
import atexit
import base64
import html
import io
import json
import ipaddress
import logging
import os
import random
import re
import socket
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

import httpx

try:  # optional dependency for /phone
    import phonenumbers
    from phonenumbers import carrier as _pn_carrier
    from phonenumbers import geocoder as _pn_geocoder
    from phonenumbers import timezone as _pn_timezone
except ImportError:
    phonenumbers = None

try:  # optional dependency for /voz (TTS neural pt-PT, gratuito, sem chave)
    import edge_tts
except ImportError:
    edge_tts = None
from telegram import BotCommand, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


def _load_env() -> None:
    """Minimal .env loader so NEOBOT_TOKEN can live in a file."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip())


logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("neobot")

# --- single-instance lock ---
_INSTANCE_LOCK = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".neobot.lock")
_lock_fd = None


def _acquire_instance_lock() -> None:
    """O_EXCL lock so a second `py bot.py` fails fast instead of Telegram 409-ing."""
    global _lock_fd
    try:
        _lock_fd = os.open(_INSTANCE_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(_lock_fd, str(os.getpid()).encode())
        atexit.register(_release_instance_lock)
    except FileExistsError:
        try:
            with open(_INSTANCE_LOCK, encoding="utf-8") as fh:
                other = fh.read().strip()
        except OSError:
            other = "?"
        logger.error("NEOBOT já está a correr (PID %s). Se for um processo morto, apague %s", other, _INSTANCE_LOCK)
        raise SystemExit(1)


def _release_instance_lock() -> None:
    global _lock_fd
    if _lock_fd is not None:
        try:
            os.close(_lock_fd)
        except OSError:
            pass
        try:
            os.remove(_INSTANCE_LOCK)
        except OSError:
            pass
        _lock_fd = None


# --- Groq configuration (shared by /ask, /google and /news) ---
GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_HEADERS = {
    "Content-Type": "application/json",
    # Groq's Cloudflare blocks Python's default UA (error 1010); curl's UA passes.
    "User-Agent": "curl/8.9.1",
}
GROQ_SYSTEM_PROMPT = os.environ.get(
    "GROQ_SYSTEM_PROMPT",
    "You are NEOBOT, a friendly assistant inside a Telegram group. "
    "Answer questions concisely (default under 120 words unless the user asks for detail). "
    "Use plain text only — no markdown, no HTML tags like <b> or **bold**. "
    "If you are unsure, say so honestly. Reply in the language the question was asked in.",
)
GOOGLE_SYSTEM_PROMPT = os.environ.get(
    "GOOGLE_SYSTEM_PROMPT",
    "You are NEOBOT's web-research mode. You are given web search results. "
    "Answer the user's question using the results, citing sources as bare URLs in parentheses. "
    "Be concise (under 150 words unless asked for detail). Plain text only — no markdown, no HTML. "
    "If the results do not answer the question, say so. Reply in the language of the question.",
)
NEWS_SYSTEM_PROMPT = os.environ.get(
    "NEWS_SYSTEM_PROMPT",
    "You are NEOBOT's news summarizer. You are given recent web search results about a topic. "
    "Summarize the latest news in up to 6 short bullet points, each starting with '• '. "
    "Include dates when available. Plain text only — no markdown, no HTML. "
    "Reply in the language of the topic (default: Portuguese of Portugal).",
)
# Simple per-user rate limit shared by /ask, /google and /news: max 5 per 60 seconds.
ASK_RATE_LIMIT = int(os.environ.get("ASK_RATE_LIMIT", "5"))
ASK_RATE_WINDOW = int(os.environ.get("ASK_RATE_WINDOW", "60"))
_ask_history: dict[int, list[float]] = {}


def _groq_key() -> str:
    return os.environ.get("GROQ_API_KEY", "").strip()


async def _groq_chat(model: str, system: str, user: str, max_tokens: int = 700) -> str:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.6,
        "max_tokens": max_tokens,
    }
    headers = {"Authorization": f"Bearer {_groq_key()}", **GROQ_HEADERS}
    async with httpx.AsyncClient(timeout=45) as client:
        resp = await client.post(GROQ_API_URL, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"].strip()


PIADAS = [
    # --- filosofia + informática ---
    "Descartes entra num café. O empregado pergunta: — Um café? Ele responde: — Não penso que sim... e desaparece. 💭",
    "Sócrates era o pior cliente de suporte: a cada resposta dizia \"mas como sabes tu isso?\" — e no fim o técnico deixou de saber se o rato estava ligado. 🏛️🖱️",
    "Gödel programou um sistema capaz de provar que ele próprio tinha bugs. Chamaram-lhe Windows. 🐛",
    "Turing e Gödel entram num bar. Um diz: — Este bar não consegue provar a própria consistência. O outro bebe mesmo assim. 🍺",
    "— Quantos filósofos são precisos para trocar uma lâmpada? — Nenhum. Primeiro têm de provar que a lâmpada existe. 💡",
    "A 1.ª lei da informática filosófica: se um programa funciona, ninguém sabe porquê. Se não funciona, também ninguém sabe porquê. 🤔",
    "Se uma árvore cai na floresta e não há ninguém por perto, faz som? Se um servidor cai às 3h da manhã e não tem monitorização, deu downtime? 🌲🖥️",
    "O gato de Schrödinger está na pasta Downloads: está e não está infetado até abrires o zip. 🐱📦",
    "Zenão do Eletó conheceu a rede da empresa: a ligação mostrava 100%, mas o ecrã nunca chegava a abrir. 🏹",
    "O mantra do programador: \"funciona na minha máquina\". O mantra do filósofo: \"a minha máquina funciona?\". 🖥️",
    "Porque é que os filósofos fazem péssimos sysadmins? Porque respondem a todos os tickets com \"depende\". 🎫",
    "Há 10 tipos de pessoas no mundo: as que entendem binário e as que ainda decidem se o copo está meio cheio ou meio vazio. 🥛",
    "Em que é que um packet suspenso pensa quando atravessa o router? Nada — só reencaminha o seu vazio existencial. 📡",
    "— O que é a consciência? — perguntou o aluno. — Um processo em execução sem logs de origem — respondeu o root. 🌳",
    "Porque é que a Cloud engana os filósofos? Porque promete existir em todo o lado sem estar em lado nenhum. ☁️",
    "O platonismo aplicado às bases de dados: os teus dados são apenas sombras imperfeitas do modelo relacional perfeito. 🗿",
    "— Dizes que a realidade é uma simulação. Prova. — 403 Forbidden. 🚫",
    # --- hackers / piratas informáticos ---
    "— Quantos hackers são precisos para trocar uma lâmpada? — Nenhum. Entram pela rede elétrica e trocam-na remotamente. 💡🔓",
    "Um hacker entra num bar, ignora o firewall, e sai com a base de dados das bebidas. 🍸🏴‍☠️",
    "O que é um pirata informático existencial? Alguém que crackeia um programa e depois passa horas a perguntar-se: \"mas afinal, o que é a propriedade?\" 🏴‍☠️💭",
    "O firewall disse ao hacker: — Tu não vais passar! O hacker respondeu: — Já passei. Isso foi a tua memória cache a reproduzir o passado. 🧱",
    "Porque é que os hackers adoram Sócrates? Porque \"só sei que nada sei\" é a melhor desculpa depois de apagarem o disco errado. 💾",
    "Em Matrix ninguém sabe se a pílula é vermelha ou azul. Na informática ninguém sabe se é problema do router ou do utilizador. Spoiler: é sempre do utilizador. 🕶️🔌",
    "O responsável de segurança pergunta ao interno: — Qual é a palavra-passe mais forte? O interno: — \"errado\", porque ninguém nunca a escreve. 🔐",
    "Um hacker filósofo deixou de fazer phishing: chegou à conclusão de que já ninguém sabe o que é verdade nem no inbox. 🎣",
    "— Quem vigia os vigilantes? — O antivírus. E quem vigia o antivírus? — As atualizações. E quem vigia as atualizações? — Ninguém, é aí que começa tudo. 👀",
]


def teclado_menu():
    """Retorna o texto do menu principal."""
    return (
        "🤖 *NEOBOT* — o teu assistente!\n\n"
        "Comandos disponíveis:\n"
        "▪️ /piada — piadas filosóficas, de informática e de hackers 🏴‍☠️\n"
        "▪️ /ask — pergunta algo à IA (ex: `/ask quem escreveu Dom Casmurro?`)\n"
        "▪️ /google — pesquisa na internet (ex: `/google últimas notícias do GPL`)\n"
        "▪️ /news — notícias da atualidade (ex: `/news tecnologia`)\n"
        "▪️ /wiki — pesquisa na Wikipédia (ex: `/wiki Portugal`)\n"
        "▪️ /image — gera uma imagem com IA (ex: `/image gato astronauta`)\n"
        "▪️ /audio — pergunta qualquer coisa: pesquiso na web e respondo em voz 🎙 (ex: `/audio notícias de hoje`)\n"
        "▪️ /voz — clipe de voz em português de Portugal 🇵🇹 (ex: `/voz boa noite` ou `/voz raquel olá!`)\n"
        "▪️ Nota de voz — envia um clip de voz e respondo em áudio 🎙 (fala à vontade!)\n"
        "▪️ /meteo — meteorologia (ex: `/meteo Lisboa`)\n"
        "▪️ /youtube — pesquisa no YouTube (ex: `/youtube tutorial python`)\n"
        "▪️ /crypto — preços de crypto (ex: `/crypto btc`)\n"
        "▪️ /webcams — webcams ao vivo por categoria (ex: `/webcams beach`)\n"
        "▪️ /cinema — filmes em cartaz\n"
        "▪️ /estreias — estreias da semana\n"
        "▪️ /imdb — info de filmes (ex: `/imdb Matrix`)\n"
        "▪️ /play — link de streaming a partir de um URL do IMDb\n"
        "▪️ /ipinfo — info de um IP/domínio\n"
        "▪️ /ipscan — portas abertas de um IP\n"
        "▪️ /iplookup — DNS inverso de um IP\n"
        "▪️ /phone — info de um número de telefone\n"
        "▪️ /torrent — procura torrents (ex: `/torrent ubuntu 22.04`)\n"
        "▪️ /download — descarrega vídeo de um link (YouTube, TikTok…)\n"
        "▪️ /mp3 — extrai o áudio de um link (ex: `/mp3 <url-youtube>`)\n"
        "▪️ /radio — rádios portuguesas + rádio parceira HellGate 🌟\n"
        "▪️ /music — gera uma música original com a tua descrição 🎼 (ex: `/music balada sobre Coimbra`)\n"
        "▪️ /streamhub — sites de streaming: filmes, séries e IPTV 📺 (ex: `/streamhub filmes`)\n"
        "▪️ /kodi — Kodi: download, repositório NEO IPTV e player 🎬\n"
        "▪️ /capcut — alternativas grátis ao CapCut 💻 (ex: `/capcut pc`)\n"
        "▪️ /iptv — IPTV mundial por página web: categorias 📡 (ex: `/iptv web`)\n"
        "▪️ /canal — procura canais IPTV 📺 (ex: `/canal sport tv`)\n"
        "▪️ /video — gera vídeo a partir de texto ou anima uma imagem 🎬 (ex: `/video um dragão a voar`)\n"
        "▪️ /opencode — executa uma tarefa de código via OpenCode local 🤖 (ex: `/opencode lista os ficheiros`)\n"
        "▪️ `/opencode_status` — estado da sessão OpenCode interativa\n"
        "▪️ /stats — estatísticas de participação 📊\n"
        "▪️ /ajuda — mostra esta mensagem\n\n"
        "Escolhe um botão abaixo ou escreve um comando! 👇"
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await update.message.reply_text(
            f"Olá, *{update.effective_user.first_name}*! 👋\n\n{teclado_menu()}",
            parse_mode="Markdown",
        )
    except Exception:  # entidades Markdown quebradas (ex: nome com _) — envia a limpo
        await update.message.reply_text(f"Olá, {update.effective_user.first_name}! 👋\n\n{teclado_menu()}")


async def neobot_mention(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Responde com uma saudação quando alguém escreve 'neobot' numa mensagem de grupo."""
    if not update.message or not update.message.text:
        return
    texto = update.message.text.lower()
    if "neobot" not in texto:
        return
    user = update.effective_user
    nome = user.first_name if user else "amigo"
    saudacao = (
        f"👋 Olá, *{nome}*! Eu sou o *NEOBOT*, o teu assistente multiusos! 🤖\n\n"
        f"Escreve */ajuda* para veres todos os comandos que eu tenho para ti! 💫"
    )
    try:
        await update.message.reply_text(saudacao, parse_mode=ParseMode.HTML)
    except Exception:
        await update.message.reply_text(saudacao)


async def cmd_ajuda(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await update.message.reply_text(teclado_menu(), parse_mode="Markdown")
    except Exception:  # texto com entidades Markdown quebradas — envia a limpo
        await update.message.reply_text(teclado_menu())






async def cmd_piada(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(random.choice(PIADAS))








def _extract_question(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str | None:
    """Query = command args, or the replied-to message text."""
    if context.args:
        return " ".join(context.args).strip()
    replied = update.message.reply_to_message
    if replied and replied.text:
        return replied.text.strip()
    return None


def _rate_limited(user_id: int) -> bool:
    now = time.monotonic()
    window = _ask_history.setdefault(user_id, [])
    window[:] = [t for t in window if now - t < ASK_RATE_WINDOW]
    if len(window) >= ASK_RATE_LIMIT:
        return True
    window.append(now)
    return False


def _strip_markup(text: str) -> str:
    """Remove markdown/HTML the model leaks so Telegram HTML never shows raw tags."""
    text = re.sub(r"<[^>]+>", "", text)          # <b>bold</b> -> bold
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)  # **bold** -> bold
    text = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"\1", text)  # *em* -> em
    text = re.sub(r"__([^_]+)__", r"\1", text)   # __bold__ -> bold
    text = re.sub(r"`([^`]+)`", r"\1", text)     # `code` -> code
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.MULTILINE)  # headings
    return html.escape(text)


async def _ddg_search(query: str, limit: int = 5) -> list[tuple[str, str, str]]:
    """DuckDuckGo HTML search fallback (POST avoids the anti-bot 202 challenge).

    Returns (title, url, snippet) triples.
    """
    async with httpx.AsyncClient(
        timeout=20,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        follow_redirects=True,
    ) as client:
        resp = await client.post("https://html.duckduckgo.com/html/", data={"q": query})
        resp.raise_for_status()
    results: list[tuple[str, str, str]] = []
    for m in re.finditer(
        r'<a[^>]+class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>.*?class="result__snippet"[^>]*>(.*?)</a>',
        resp.text,
        re.S,
    ):
        url, title, snippet = m.group(1), m.group(2), m.group(3)
        if url.startswith("//duckduckgo.com/l/?uddg="):
            url = urllib.parse.unquote(url.split("uddg=")[1].split("&")[0])
        clean = lambda s: html.unescape(re.sub(r"<[^>]+>", "", s)).strip()  # noqa: E731
        results.append((clean(title), url, clean(snippet)))
        if len(results) >= limit:
            break
    return results


async def cmd_google(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    author = user.first_name if user else "Alguém"

    query = _extract_question(update, context)
    if not query:
        await update.message.reply_text(
            "Como usar:\n`/google últimas notícias do GPL`\n\n"
            "Ou responde (reply) a uma mensagem com `/google` para eu pesquisar sobre ela.",
            parse_mode="Markdown",
        )
        return

    if user and _rate_limited(user.id):
        await update.message.reply_text(
            "⏳ Muitas pesquisas seguidas! Espera um pouco e tenta de novo."
        )
        return

    thinking = await update.message.reply_text("🌐 A pesquisar na internet...")
    try:
        results = await _ddg_search(query)
        if not results:
            await thinking.edit_text("🔍 Não encontrei resultados úteis. Tenta reformular a pesquisa.")
            return
        listing = "\n".join(
            f"{i}. {t} — {u}\n   {s}" for i, (t, u, s) in enumerate(results, 1)
        )
        answer = "Principais resultados:\n\n" + listing
    except Exception:
        logger.exception("Falha na pesquisa /google")
        await thinking.edit_text("❌ A pesquisa falhou agora. Tenta outra vez em instantes.")
        return

    answer = _strip_markup(answer)
    if len(answer) > 4000:
        answer = answer[:3990] + "…"
    header = f"🌐 *{author}* pesquisou:\n❝{query[:180]}❞\n\n"
    try:
        await thinking.edit_text(header + answer, parse_mode=ParseMode.HTML)
    except Exception:
        await thinking.edit_text(f"🌐 {author} pesquisou:\n❝{query[:180]}❞\n\n{answer}")


async def cmd_ask(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    author = user.first_name if user else "Alguém"

    if not _groq_key() and not _opencode_bin():
        await update.message.reply_text(
            "🧠 A minha IA ainda não está configurada — o admin precisa de adicionar "
            "`GROQ_API_KEY` ou instalar o OpenCode. Volta em breve!",
            parse_mode="Markdown",
        )
        return

    question = _extract_question(update, context)
    if not question:
        await update.message.reply_text(
            "Como usar:\n`/ask qual é a capital do Japão?`\n\n"
            "Ou responde (reply) a uma mensagem com `/ask` para eu responder a ela.",
            parse_mode="Markdown",
        )
        return

    if user and _rate_limited(user.id):
        await update.message.reply_text(
            "⏳ Muitas perguntas seguidas! Espera um pouco e tenta de novo."
        )
        return

    thinking = await update.message.reply_text("🧠 A pensar (com pesquisa web)...")

    # Pesquisa web primeiro (mesmo motor do /google) para dados atuais
    fonte = ""
    contexto_web = ""
    try:
        resultados = await _ddg_search(question, limit=5)
    except Exception:
        logger.exception("Pesquisa falhou no /ask")
        resultados = []
    if resultados:
        contexto_web = "\n".join(
            f"[{i + 1}] {t} — {s} (fonte: {u})" for i, (t, u, s) in enumerate(resultados)
        )
        fonte = urllib.parse.urlparse(resultados[0][1]).netloc or ""

    # Motor principal: IA do OpenCode (muse-spark free); fallback: Groq
    cerebro = "OpenCode"
    try:
        resposta = await _opencode_ask(question, contexto_web)
    except Exception:
        logger.warning("OpenCode falhou no /ask — tento Groq", exc_info=True)
        cerebro = "Groq"
        if not _groq_key():
            await thinking.edit_text(
                "❌ Nenhuma IA disponível agora (OpenCode indisponível e sem GROQ_API_KEY)."
            )
            return
        try:
            user_content = f"{author} pergunta: {question}"
            if contexto_web:
                user_content += f"\n\nContexto web:\n{contexto_web}"
            resposta = await _groq_chat(GROQ_MODEL, GROQ_SYSTEM_PROMPT, user_content)
        except httpx.HTTPStatusError as exc:
            logger.warning("Groq HTTP %s: %s", exc.response.status_code, exc.response.text[:200])
            await thinking.edit_text(
                "😅 A IA está sobrecarregada ou indisponível neste momento. Tenta outra vez daqui a pouco."
            )
            return
        except Exception:
            logger.exception("Falha ao contactar a Groq")
            await thinking.edit_text("❌ Nenhuma IA respondeu agora. Tenta outra vez em instantes.")
            return

    # Strip any markup the model leaks, then escape for Telegram HTML.
    answer = _strip_markup(resposta)
    # Telegram HTML messages cap at 4096 chars.
    if len(answer) > 4000:
        answer = answer[:3990] + "…"
    rodape = f"\n\n🧠 {cerebro}" + (f" · 🔗 {fonte}" if fonte else "")
    header = f"💬 *{author}* perguntou:\n❝{question[:180]}❞\n\n"
    try:
        await thinking.edit_text(header + answer + rodape, parse_mode=ParseMode.HTML)
    except Exception:
        await thinking.edit_text(f"💬 {author} perguntou:\n❝{question[:180]}❞\n\n{answer}{rodape}")


# --- /news: recent news by category ---

NEWS_CATEGORIES = {
    "politica": "política",
    "tecnologia": "tecnologia",
    "desporto": "desporto",
    "economia": "economia",
    "mundo": "internacional mundo",
    "cultura": "cultura e entretenimento",
    "ciencia": "ciência",
    "saude": "saúde",
}

NEWS_FALLBACK_HTML = (
    "📰 Como usar:\n`/news <categoria ou tema>`\n\n"
    "Categorias disponíveis:\n"
    "▪️ /news politica\n"
    "▪️ /news tecnologia\n"
    "▪️ /news desporto\n"
    "▪️ /news economia\n"
    "▪️ /news mundo\n"
    "▪️ /news cultura\n"
    "▪️ /news ciencia\n"
    "▪️ /news saude\n\n"
    "Também podes pedir qualquer tema: `/news fifa mundial 2026`"
)


async def _google_news_rss(query: str, limit: int = 8) -> list[tuple[str, str, str]]:
    """Google News RSS — real article titles with publication dates (HTTP 200, no anti-bot)."""
    from urllib.parse import quote
    url = f"https://news.google.com/rss/search?q={quote(query)}&hl=pt-PT&gl=PT&ceid=PT:pt-150"
    async with httpx.AsyncClient(
        timeout=20,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        follow_redirects=True,
    ) as client:
        resp = await client.get(url)
        resp.raise_for_status()
    items: list[tuple[str, str, str]] = []
    for m in re.finditer(
        r"<item><title>(.*?)</title><link>(.*?)</link>.*?<pubDate>(.*?)</pubDate>",
        resp.text,
        re.S,
    ):
        clean = lambda s: html.unescape(re.sub(r"<!\\[CDATA\\[|]]>|<[^>]+>", "", s)).strip()  # noqa: E731
        items.append((clean(m.group(1)), m.group(2), clean(m.group(3))))
        if len(items) >= limit:
            break
    return items

async def cmd_news(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    author = user.first_name if user else "Alguém"

    topic = _extract_question(update, context)
    if not topic:
        await update.message.reply_text(NEWS_FALLBACK_HTML, parse_mode="Markdown")
        return

    # Map known category aliases (also match accented input like "política").
    normalized = topic.lower().strip()
    for alias, label in NEWS_CATEGORIES.items():
        if normalized == alias or normalized.rstrip("s") == alias.rstrip("s") or normalized == label:
            topic = f"notícias {label} hoje Portugal"
            break

    if user and _rate_limited(user.id):
        await update.message.reply_text(
            "⏳ Muitas pesquisas seguidas! Espera um pouco e tenta de novo."
        )
        return

    thinking = await update.message.reply_text("📰 A procurar as notícias mais recentes...")
    hoje_str = datetime.now().strftime("%d/%m/%Y")
    try:
        results = await _google_news_rss(topic)
        if results:
            listing = "\n".join(
                f"• {t} — {d}" for t, _, d in results
            )
            user_content = (
                f"Data de hoje: {hoje_str}. Notícias recentes sobre: {topic}\n\n"
                f"Manchetes com datas de publicação:\n{listing}\n\n"
                "Resume as notícias mais recentes e relevantes em bullets."
            )
        else:
            results = await _ddg_search(f"{topic} notícias {hoje_str}")
            if results:
                listing = "\n".join(
                    f"• {t}: {d} ({u})" for t, u, d in results
                )
                user_content = (
                    f"Data de hoje: {hoje_str}. Notícias recentes sobre: {topic}\n\n"
                    f"Resultados da pesquisa:\n{listing}\n\n"
                    "Resume as notícias mais recentes e relevantes em bullets. "
                    "Se os resultados não tiverem notícias concretas, diz o que encontraste."
                )
            else:
                # No search results — let the model answer from its own knowledge, flagged as such.
                user_content = f"Quais são as notícias mais recentes sobre: {topic}? (sem resultados de pesquisa disponíveis — responde com cautela)"
    except Exception:
        logger.exception("Falha na pesquisa /news")
        results = []
        user_content = f"Quais são as notícias mais recentes sobre: {topic}?"

    if not _groq_key():
        # No Groq key: fall back to raw DDG results list.
        if results:
            listing = "\n".join(
                f"{i}. {t} — {u}\n   {s}" for i, (t, u, s) in enumerate(results, 1)
            )
            answer = "Principais notícias encontradas:\n\n" + listing
        else:
            await thinking.edit_text("🔍 Não encontrei notícias agora. Tenta outra vez em instantes.")
            return
    else:
        try:
            answer = await _groq_chat(GROQ_MODEL, NEWS_SYSTEM_PROMPT, user_content, max_tokens=800)
        except httpx.HTTPStatusError as exc:
            logger.warning("Groq HTTP %s: %s", exc.response.status_code, exc.response.text[:200])
            # Fall back to raw results if the AI fails.
            if results:
                answer = "Principais notícias encontradas:\n\n" + "\n".join(
                    f"{i}. {t} — {u}\n   {s}" for i, (t, u, s) in enumerate(results, 1)
                )
            else:
                await thinking.edit_text("❌ Não consegui resumir as notícias agora. Tenta outra vez em instantes.")
                return
        except Exception:
            logger.exception("Falha ao contactar a Groq para /news")
            if results:
                answer = "Principais notícias encontradas:\n\n" + "\n".join(
                    f"{i}. {t} — {u}\n   {s}" for i, (t, u, s) in enumerate(results, 1)
                )
            else:
                await thinking.edit_text("❌ Não consegui resumir as notícias agora. Tenta outra vez em instantes.")
                return

    answer = _strip_markup(answer)
    if len(answer) > 4000:
        answer = answer[:3990] + "…"
    header = f"📰 *{author}* pediu notícias de:\n❝{topic[:180]}❞\n\n"
    try:
        await thinking.edit_text(header + answer, parse_mode=ParseMode.HTML)
    except Exception:
        await thinking.edit_text(f"📰 {author} pediu notícias de:\n❝{topic[:180]}❞\n\n{answer}")


# --- comandos extra: wiki, img, meteo, youtube, crypto, cinema, estreias, imdb, play, ipinfo, ipscan, iplookup, phone ---

UA_BROWSER = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
}


def _usage(text: str) -> str:
    return text


async def _http_get(url: str, *, timeout: float = 20, headers: dict | None = None) -> httpx.Response:
    async with httpx.AsyncClient(timeout=timeout, headers=headers or UA_BROWSER, follow_redirects=True) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp


# --- /wiki ---

async def cmd_wiki(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    termo = " ".join(context.args).strip()
    if not termo:
        await update.message.reply_text("Como usar:\n`/wiki Portugal`", parse_mode="Markdown")
        return
    thinking = await update.message.reply_text("📚 A procurar na Wikipédia...")
    try:
        resp = await _http_get(
            "https://pt.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(termo.replace(" ", "_"))
        )
        data = resp.json()
    except httpx.HTTPStatusError:
        data = None
    except Exception:
        logger.exception("Falha /wiki")
        await thinking.edit_text("❌ Não consegui falar com a Wikipédia agora. Tenta outra vez.")
        return

    if not data or data.get("type") == "https://mediawiki.org/wiki/HyperSwitch/errors/not_found":
        # Fallback: search API for close matches.
        try:
            resp = await _http_get(
                "https://pt.wikipedia.org/w/api.php?action=query&list=search&format=json&srlimit=5&srsearch="
                + urllib.parse.quote(termo)
            )
            hits = resp.json().get("query", {}).get("search", [])
        except Exception:
            hits = []
        if hits:
            listing = "\n".join(
                f"▪️ {html.escape(h['title'])}" for h in hits
            )
            await thinking.edit_text(
                f"🔍 Não encontrei uma página exata para “{html.escape(termo)}”. Talvez te refiras a:\n\n{listing}",
                parse_mode=ParseMode.HTML,
            )
        else:
            await thinking.edit_text(f"🔍 Não encontrei nada na Wikipédia sobre “{termo}”.")
        return

    title = html.escape(data.get("title", termo))
    extract = html.escape(data.get("extract", "")[:900])
    url = data.get("content_urls", {}).get("desktop", {}).get("page", "")
    answer = f"📚 *{title}*\n\n{extract}"
    if url:
        answer += f"\n\n{url}"
    try:
        await thinking.edit_text(answer, parse_mode=ParseMode.HTML)
    except Exception:
        await thinking.edit_text(answer)


# --- /image (motores locais: WebUI/A1111, Diffusers e stable-diffusion.cpp; nuvem: HF e Pollinations) ---
#
# Ordem de tentativa: os motores locais configurados primeiro (é o que se dá ao bot
# — GPU própria ou CPU, sem quota), depois a nuvem. Cada motor é opcional: só entra
# na lista se estiver configurado, por isso sem nada montado o comportamento é o
# antigo (HF → Pollinations).
#
#   SD_WEBUI_URL=http://127.0.0.1:7860        WebUI (AUTOMATIC1111) com --api
#   SD_DIFFUSERS_MODEL=stabilityai/sdxl-turbo diffusers + torch instalados (pip)
#   SD_CPP_BIN=/opt/sd/sd-cli                 binário do stable-diffusion.cpp
#   SD_CPP_MODEL=/opt/sd/modelo.safetensors   modelo .safetensors/.gguf/.ckpt
#   SD_CPP_ARGS="--clip_l ... --t5xxl ..."    argumentos extra (FLUX, Qwen, etc.)
#
# Afinação opcional: SD_WEBUI_PASSOS/PASSOS, SD_WEBUI_LARGURA/ALTURA, SD_WEBUI_CFG,
# SD_WEBUI_SAMPLER, SD_WEBUI_AUTH (utilizador:password), SD_DIFFUSERS_PASSOS/GUIDANCE/
# LARGURA/ALTURA, SD_CPP_PASSOS/LARGURA/ALTURA, IMAGE_NEGATIVE e IMAGE_TIMEOUT_LOCAL.

_HF_IMAGE_MODEL = "Tongyi-MAI/Z-Image-Turbo"  # rápido, barato em créditos HF
_IMAGE_NEGATIVO = os.environ.get(
    "IMAGE_NEGATIVE", "blurry, low quality, watermark, text, extra fingers, deformed"
)


def _image_env(nome: str, omissao, tipo=int):
    """Lê uma variável de afinação do /image; valor inválido cai na omissão."""
    bruto = os.environ.get(nome, "").strip()
    if not bruto:
        return omissao
    try:
        return tipo(bruto)
    except ValueError:
        logger.warning("/image: %s=%r inválido — a usar %r", nome, bruto, omissao)
        return omissao


_IMAGE_TIMEOUT_LOCAL = max(30, _image_env("IMAGE_TIMEOUT_LOCAL", 420))


def _imagem_para_jpeg(dados: bytes, qualidade: int = 92) -> bytes | None:
    """Reencoda para JPEG (mais leve no Telegram e igual em todos os motores)."""
    try:
        from PIL import Image
    except ImportError:
        return dados  # pillow em falta: envia como veio
    try:
        with Image.open(io.BytesIO(dados)) as img:
            buf = io.BytesIO()
            img.convert("RGB").save(buf, "JPEG", quality=qualidade)
        return buf.getvalue()
    except Exception:
        logger.warning("/image: não consegui reencodar o resultado — a enviar original")
        return dados


def _hf_token() -> str:
    return os.environ.get("HF_TOKEN", "").strip()


async def _hf_image(prompt: str) -> bytes | None:
    """Gera uma imagem via HF Inference Providers (rota automática de providers).

    Usa o cliente oficial huggingface_hub, que encaminha para fal-ai/replicate/etc.
    Devolve None (→ motor seguinte) se não houver token, créditos ou falha.
    """
    token = _hf_token()
    if not token:
        return None
    try:
        from huggingface_hub import AsyncInferenceClient
    except ImportError:
        logger.warning("/image: huggingface_hub não instalado — a saltar a HF")
        return None
    client = AsyncInferenceClient(token=token, provider="auto")
    try:
        img = await asyncio.wait_for(
            client.text_to_image(prompt[:800], model=_HF_IMAGE_MODEL), timeout=120
        )
    except Exception as exc:
        logger.warning("HF /image falhou: %s: %s", type(exc).__name__, str(exc)[:200])
        return None
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()


# ── stable-diffusion.cpp (binário local, CPU ou GPU — leejet/stable-diffusion.cpp) ──


def _sd_cpp_bin() -> str | None:
    """Caminho do executável `sd-cli` (ou do antigo `sd`), se existir."""
    import shutil

    escolhido = os.environ.get("SD_CPP_BIN", "").strip()
    if escolhido:
        return escolhido if os.path.isfile(escolhido) else None
    for nome in ("sd-cli", "sd", "sd-cli.exe", "sd.exe"):
        caminho = shutil.which(nome)
        if caminho:
            return caminho
    return None


def _sd_cpp_modelo() -> str | None:
    """Modelo a usar: SD_CPP_MODEL, ou o primeiro ficheiro de pesos em ./models ou ~/models."""
    escolhido = os.environ.get("SD_CPP_MODEL", "").strip()
    if escolhido:
        return escolhido if os.path.isfile(escolhido) else None
    for pasta in ("models", os.path.join(os.path.expanduser("~"), "models")):
        if not os.path.isdir(pasta):
            continue
        for ficheiro in sorted(os.listdir(pasta)):
            if ficheiro.lower().endswith((".safetensors", ".gguf", ".ckpt", ".pth")):
                return os.path.join(pasta, ficheiro)
    return None


def _sd_cpp_imagem_sync(prompt: str) -> bytes | None:
    """Corre o `sd-cli` por subprocesso (bloqueante: chamar num thread)."""
    import shlex
    import subprocess

    binario, modelo = _sd_cpp_bin(), _sd_cpp_modelo()
    if not binario or not modelo:
        return None
    largura = _image_env("SD_CPP_LARGURA", 768)
    altura = _image_env("SD_CPP_ALTURA", 768)
    passos = _image_env("SD_CPP_PASSOS", 20)
    with tempfile.TemporaryDirectory(prefix="neobot-sdcpp-") as pasta:
        saida = os.path.join(pasta, "imagem.png")
        cmd = [
            binario,
            "-m", modelo,
            "-p", prompt[:800],
            "-n", _IMAGE_NEGATIVO,
            "-o", saida,
            "-W", str(largura),
            "-H", str(altura),
            "--steps", str(passos),
            "-s", str(random.randint(1, 2**31 - 1)),
            "-t", str(max(1, (os.cpu_count() or 4))),
        ]
        extra = os.environ.get("SD_CPP_ARGS", "").strip()
        if extra:
            cmd.extend(shlex.split(extra))
        try:
            res = subprocess.run(
                cmd, capture_output=True, text=True, timeout=_IMAGE_TIMEOUT_LOCAL
            )
        except subprocess.TimeoutExpired:
            logger.warning("sd.cpp /image: tempo esgotado (%ss)", _IMAGE_TIMEOUT_LOCAL)
            return None
        if res.returncode != 0 or not os.path.isfile(saida):
            logger.warning(
                "sd.cpp /image falhou (rc=%s): %s",
                res.returncode,
                (res.stderr or res.stdout)[-300:].strip(),
            )
            return None
        with open(saida, "rb") as fh:
            return _imagem_para_jpeg(fh.read())


# ── WebUI (AUTOMATIC1111) — API REST /sdapi/v1/txt2img ─────────────────────────────


def _sd_webui_url() -> str:
    return os.environ.get("SD_WEBUI_URL", "").strip().rstrip("/")


async def _sd_webui_image(prompt: str) -> bytes | None:
    """Pede a imagem à API da WebUI (arrancada com --api)."""
    base = _sd_webui_url()
    if not base:
        return None
    payload = {
        "prompt": prompt[:800],
        "negative_prompt": _IMAGE_NEGATIVO,
        "steps": _image_env("SD_WEBUI_PASSOS", 25),
        "width": _image_env("SD_WEBUI_LARGURA", 768),
        "height": _image_env("SD_WEBUI_ALTURA", 768),
        "cfg_scale": _image_env("SD_WEBUI_CFG", 7.0, float),
        "sampler_name": os.environ.get("SD_WEBUI_SAMPLER", "DPM++ 2M").strip() or "DPM++ 2M",
        "send_images": True,
        "save_images": False,
    }
    auth: tuple[str, str] | None = None
    credenciais = os.environ.get("SD_WEBUI_AUTH", "").strip()  # utilizador:password
    if ":" in credenciais:
        utilizador, _, password = credenciais.partition(":")
        auth = (utilizador, password)
    try:
        async with httpx.AsyncClient(timeout=_IMAGE_TIMEOUT_LOCAL) as client:
            resp = await client.post(f"{base}/sdapi/v1/txt2img", json=payload, auth=auth)
            resp.raise_for_status()
            imagens = resp.json().get("images") or []
    except Exception as exc:
        logger.warning("WebUI /image falhou: %s: %s", type(exc).__name__, str(exc)[:200])
        return None
    if not imagens:
        logger.warning("WebUI /image: resposta sem imagens")
        return None
    import base64

    dados = str(imagens[0])
    if dados.startswith("data:image"):
        dados = dados.partition(",")[2]
    try:
        return _imagem_para_jpeg(base64.b64decode(dados))
    except Exception:
        logger.warning("WebUI /image: imagem em base64 inválida")
        return None


# ── Diffusers (biblioteca Python: o modelo corre no próprio processo) ─────────────

_DIFFUSERS_CACHE: dict = {"modelo": None, "pipe": None}


def _diffusers_imagem_sync(prompt: str) -> bytes | None:
    """Corre um pipeline diffusers (bloqueante: chamar num thread)."""
    modelo = os.environ.get("SD_DIFFUSERS_MODEL", "").strip()
    if not modelo:
        return None
    try:
        import torch
        from diffusers import AutoPipelineForText2Image
    except ImportError:
        logger.info("/image: diffusers/torch não instalados — motor saltado")
        return None
    if _DIFFUSERS_CACHE["modelo"] != modelo:
        if torch.cuda.is_available():
            dispositivo, precisao = "cuda", torch.float16
        else:
            dispositivo, precisao = "cpu", torch.float32
        pipe = AutoPipelineForText2Image.from_pretrained(modelo, torch_dtype=precisao)
        pipe.to(dispositivo)
        _DIFFUSERS_CACHE.update(modelo=modelo, pipe=pipe)
        logger.info("/image: diffusers carregou %s em %s", modelo, dispositivo)
    pipe = _DIFFUSERS_CACHE["pipe"]
    # Modelos turbo/schnell/lightning/LCM querem poucos passos e guidance 0.
    rapido = re.search(r"turbo|schnell|lightning|lcm|z-image", modelo, re.I) is not None
    imagem = pipe(
        prompt=prompt[:800],
        negative_prompt=_IMAGE_NEGATIVO,
        num_inference_steps=_image_env("SD_DIFFUSERS_PASSOS", 4 if rapido else 28),
        guidance_scale=_image_env("SD_DIFFUSERS_GUIDANCE", 0.0 if rapido else 7.0, float),
        width=_image_env("SD_DIFFUSERS_LARGURA", 768),
        height=_image_env("SD_DIFFUSERS_ALTURA", 768),
    ).images[0]
    buf = io.BytesIO()
    imagem.save(buf, "JPEG", quality=92)
    return buf.getvalue()


# ── Último recurso: Pollinations (sem chave, sem quota) ───────────────────────────


def _pollinations_image_url(prompt: str) -> str:
    return (
        "https://image.pollinations.ai/prompt/" + urllib.parse.quote(prompt)
        + f"?width=1024&height=1024&nologo=true&model=z-image&seed={random.randint(1, 999999)}"
    )


async def _pollinations_image(prompt: str) -> bytes | None:
    resp = await _http_get(_pollinations_image_url(prompt), timeout=120)
    resp.raise_for_status()
    return _imagem_para_jpeg(resp.content)


# ── Cadeia de motores ─────────────────────────────────────────────────────────────


def _motores_disponiveis() -> list[tuple[str, str]]:
    """(nome mostrado, chave) dos motores prontos, pela ordem em que serão tentados."""
    motores: list[tuple[str, str]] = []
    if _sd_webui_url():
        motores.append(("WebUI A1111", "webui"))
    if os.environ.get("SD_DIFFUSERS_MODEL", "").strip():
        motores.append(("Diffusers", "diffusers"))
    if _sd_cpp_bin() and _sd_cpp_modelo():
        motores.append(("stable-diffusion.cpp", "sd_cpp"))
    if _hf_token():
        motores.append(("HF · Z-Image-Turbo", "hf"))
    motores.append(("Pollinations", "pollinations"))
    return motores


async def _gerar_imagem(prompt: str) -> tuple[bytes | None, str]:
    """Tenta os motores por ordem e devolve (bytes da imagem, motor que respondeu)."""
    for nome, chave in _motores_disponiveis():
        try:
            if chave == "webui":
                dados = await _sd_webui_image(prompt)
            elif chave == "diffusers":
                dados = await asyncio.wait_for(
                    asyncio.to_thread(_diffusers_imagem_sync, prompt),
                    timeout=_IMAGE_TIMEOUT_LOCAL,
                )
            elif chave == "sd_cpp":
                dados = await asyncio.wait_for(
                    asyncio.to_thread(_sd_cpp_imagem_sync, prompt),
                    timeout=_IMAGE_TIMEOUT_LOCAL,
                )
            elif chave == "hf":
                dados = await _hf_image(prompt)
            else:
                dados = await _pollinations_image(prompt)
        except Exception as exc:
            logger.warning(
                "/image: motor %s falhou: %s: %s", nome, type(exc).__name__, str(exc)[:200]
            )
            continue
        if dados:
            logger.info("/image: gerou com %s", nome)
            return dados, nome
    return None, ""


async def cmd_img(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    prompt = " ".join(context.args).strip()
    if not prompt:
        await update.message.reply_text(
            "Como usar:\n`/image gato astronauta a flutuar no espaço`\n\n"
            "Motores locais (WebUI A1111, Diffusers, stable-diffusion.cpp) quando "
            "estão configurados; senão HF `Z-Image-Turbo` e Pollinations.",
            parse_mode="Markdown",
        )
        return
    if user and _rate_limited(user.id):
        await update.message.reply_text("⏳ Muitas imagens seguidas! Espera um pouco.")
        return
    motores = _motores_disponiveis()
    thinking = await update.message.reply_text(f"🎨 A gerar a imagem ({motores[0][0]})...")
    image_bytes, fonte = await _gerar_imagem(prompt)
    if image_bytes is None:
        await thinking.edit_text(
            "❌ Nenhum motor conseguiu gerar a imagem agora. Tenta outra vez em instantes."
        )
        return
    caption = f"🎨 {html.escape(prompt[:200])} — via {html.escape(fonte)}"
    try:
        await update.message.reply_photo(photo=image_bytes, caption=caption, parse_mode=ParseMode.HTML)
        await thinking.delete()
    except Exception:
        logger.exception("Falha ao enviar foto /img")
        await thinking.edit_text(f"🎨 A imagem foi gerada ({fonte}), mas não consegui enviá-la.")


# --- /audio: pesquisa na web e responde por voz a tudo o que seja pedido ---

_AUDIO_WEB_SYSTEM = (
    "You are NEOBOT's voice mode. You receive the user's text plus fresh web search results. "
    "If the text is a question or request for information, answer it using the search results "
    "in Portuguese of Portugal, under 90 words, spoken style (plain text, no markdown, no lists, no URLs). "
    "If the results are irrelevant or missing, answer from your own knowledge. "
    "If the text is NOT a question (a greeting, an announcement or text meant to be read out loud), "
    "reply with exactly the same text, unchanged."
)


async def _tts_fallback_google(texto: str) -> bytes | None:
    """Google Translate TTS (sotaque pt-BR) — fallback se o edge-tts falhar."""
    lang = "ru" if re.search(r"[а-яА-ЯёЁ]", texto) else "pt"
    chunks: list[str] = []
    rest = texto
    while rest:
        if len(rest) <= 190:
            chunks.append(rest)
            break
        cut = rest.rfind(" ", 0, 190)
        if cut < 40:
            cut = 190
        chunks.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    audio = bytearray()
    try:
        async with httpx.AsyncClient(timeout=30, headers=UA_BROWSER, follow_redirects=True) as client:
            for i, chunk in enumerate(chunks):
                resp = await client.get(
                    "https://translate.google.com/translate_tts",
                    params={"ie": "UTF-8", "q": chunk, "tl": lang, "client": "tw-ob", "total": len(chunks), "idx": i, "voice": "male"},
                )
                resp.raise_for_status()
                if resp.content[:2] not in (b"\xff\xf3", b"\xff\xf2") and resp.content[:3] != b"ID3":
                    raise ValueError("não é áudio")
                audio.extend(resp.content)
    except Exception:
        logger.exception("TTS Google de fallback falhou")
        return None
    return bytes(audio) or None


async def _responder_em_voz(msg, thinking, texto_lido: str, resposta: str, voz: str, fonte: str = "") -> None:
    """Converte a resposta em voz pt-PT e envia como nota de voz (fallback Google)."""
    nome = "Duarte" if voz.endswith("DuarteNeural") else "Raquel"
    audio = None
    if edge_tts is not None:
        try:
            audio = await asyncio.wait_for(_voz_gerar(resposta, voz), timeout=90)
        except Exception:
            logger.exception("edge-tts falhou no /audio")
    if not audio:
        audio = await _tts_fallback_google(resposta)
        nome = "Google TTS"
    if not audio:
        await thinking.edit_text("❌ Não consegui gerar a voz agora. Tenta outra vez num instante.")
        return
    caption = f"🗣 {html.escape(texto_lido[:140])}"
    if resposta.strip() != texto_lido.strip():
        caption += f"\n🤖 {html.escape(resposta[:300])}"
    if fonte:
        caption += f"\n🔗 {html.escape(fonte)}"
    caption += f"\n🎙 {nome}"
    try:
        await msg.reply_voice(voice=audio, caption=caption, parse_mode=ParseMode.HTML)
        await thinking.delete()
    except Exception:
        logger.exception("Falha ao enviar voz /audio")
        await thinking.edit_text("❌ A voz foi gerada, mas o Telegram não aceitou o ficheiro. Tenta algo mais curto.")


async def cmd_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Pergunta por texto e ouve a resposta da IA em voz pt-PT; responde em voz a clips de voz."""
    msg = update.message
    user = update.effective_user
    texto = " ".join(context.args).strip()
    voz = _VOZES_PT["duarte"]
    partes = texto.split(" ", 1)
    if len(partes) == 2 and partes[0].lower() in _VOZES_PT:
        voz = _VOZES_PT[partes[0].lower()]
        texto = partes[1].strip()

    # Respondendo a um clip de voz (ou áudio): transcreve e responde em áudio
    alvo = msg.reply_to_message
    if alvo and (alvo.voice or alvo.audio):
        await _processar_voz(update, context, "falar", None)
        return

    if not texto:
        await msg.reply_text(
            "🎙 *Audio — pergunta qualquer coisa, respondo em voz*\n\n"
            "• `/audio quem ganhou as eleições?` → pesquiso na web e respondo em voz\n"
            "• `/audio previsão do tempo para amanhã em Lisboa` → resposta atualizada em voz\n"
            "• `/audio bem-vindos ao grupo!` → leio o teu texto em voz\n"
            "• `/audio raquel <texto>` → voz feminina\n"
            "• Responde a um clip de voz com `/audio` → respondo em áudio ao que disseste",
            parse_mode="Markdown",
        )
        return
    if user and _rate_limited(user.id):
        await msg.reply_text("⏳ Muitos pedidos seguidos! Espera um pouco.")
        return
    if len(texto) > 1000:
        await msg.reply_text("✂️ Texto demasiado longo — máximo de 1000 caracteres.")
        return

    thinking = await msg.reply_text("🌐 A pesquisar e a preparar a voz...")

    # Pesquisa web sempre (reutiliza o motor do /google); a IA decide se usa
    # os resultados (pergunta) ou se lê o texto tal e qual (anúncio/leitura).
    resposta = ""
    fonte = ""
    try:
        resultados = await _ddg_search(texto, limit=5)
    except Exception:
        logger.exception("Pesquisa falhou no /audio")
        resultados = []
    if _groq_key():
        try:
            if resultados:
                contexto_web = "\n".join(
                    f"[{i + 1}] {t} — {s} (fonte: {u})" for i, (t, u, s) in enumerate(resultados)
                )
                user_content = f"Texto do utilizador: {texto}\n\nResultados da pesquisa:\n{contexto_web}"
                fonte = urllib.parse.urlparse(resultados[0][1]).netloc or ""
            else:
                user_content = f"Texto do utilizador: {texto}"
            resposta = (
                await asyncio.wait_for(
                    _groq_chat(GROQ_MODEL, _AUDIO_WEB_SYSTEM, user_content, max_tokens=500),
                    timeout=60,
                )
            ).strip()
        except Exception:
            logger.exception("IA falhou no /audio")
            resposta = ""
    if not resposta:
        resposta = texto  # sem IA disponível: lê o texto tal e qual
    await _responder_em_voz(msg, thinking, texto, resposta, voz, fonte)


# --- /voz (TTS neural pt-PT via edge-tts: vozes Duarte e Raquel) ---

_VOZES_PT = {
    "duarte": "pt-PT-DuarteNeural",   # masculina (default)
    "raquel": "pt-PT-RaquelNeural",   # feminina
}
_VOZ_LIMITE = 3000


async def _voz_gerar(texto: str, voz: str) -> bytes | None:
    """Gera MP3 pt-PT com o edge-tts (Microsoft Neural, gratuito, sem chave)."""
    if edge_tts is None:
        return None
    comunicar = edge_tts.Communicate(texto, voz)
    buf = bytearray()
    async for chunk in comunicar.stream():
        if chunk["type"] == "audio":
            buf.extend(chunk["data"])
    return bytes(buf) or None


async def cmd_voz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Responde com um clip de voz em português de Portugal (Duarte/Raquel)."""
    texto = " ".join(context.args).strip()
    voz = _VOZES_PT["duarte"]
    # /voz raquel <texto> | /voz duarte <texto> — escolha de voz
    partes = texto.split(" ", 1)
    if len(partes) == 2 and partes[0].lower() in _VOZES_PT:
        voz = _VOZES_PT[partes[0].lower()]
        texto = partes[1].strip()
    if not texto:
        await update.message.reply_text(
            "🎙 *Voz pt-PT*\n\n"
            "Usa: `/voz <texto>` — voz do Duarte (masculina)\n"
            "Ou: `/voz raquel <texto>` — voz da Raquel (feminina)\n\n"
            "Exemplo: `/voz boa noite, até amanhã!`",
            parse_mode="Markdown",
        )
        return
    user = update.effective_user
    if user and _rate_limited(user.id):
        await update.message.reply_text("⏳ Muitos pedidos seguidos! Espera um pouco.")
        return
    if len(texto) > _VOZ_LIMITE:
        await update.message.reply_text(f"✂️ Texto demasiado longo — máximo de {_VOZ_LIMITE} caracteres.")
        return
    thinking = await update.message.reply_text("🎙 A gerar a voz pt-PT...")
    try:
        audio = await asyncio.wait_for(_voz_gerar(texto, voz), timeout=90)
    except Exception:
        logger.exception("Falha /voz")
        await thinking.edit_text("❌ Não consegui gerar a voz agora. Tenta outra vez num instante.")
        return
    if not audio:
        await thinking.edit_text("❌ O motor de voz não está disponível neste ambiente.")
        return
    nome = "Duarte" if voz.endswith("DuarteNeural") else "Raquel"
    try:
        await update.message.reply_voice(
            voice=audio,
            caption=f"🎙 {nome} • {html.escape(texto[:140])}",
            parse_mode=ParseMode.HTML,
        )
        await thinking.delete()
    except Exception:
        logger.exception("Falha ao enviar voz /voz")
        await thinking.edit_text("❌ A voz foi gerada, mas o Telegram não aceitou o ficheiro.")


# --- /ouvir e /falar: le clips de voz (Whisper na Groq) e responde por texto ou voz pt-PT ---

_WHISPER_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
_HF_WHISPER_URL = "https://router.huggingface.co/hf-inference/models/openai/whisper-large-v3-turbo"
_WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "whisper-large-v3-turbo")
_VOZ_AI_MAX_MB = 20


def _audio_content_type(nome: str) -> str:
    nome = (nome or "").lower()
    if nome.endswith(".ogg") or nome.endswith(".oga"):
        return "audio/ogg"
    if nome.endswith(".mp3"):
        return "audio/mpeg"
    if nome.endswith(".wav"):
        return "audio/wav"
    if nome.endswith(".m4a") or nome.endswith(".mp4"):
        return "audio/mp4"
    return "application/octet-stream"


async def _transcrever_audio(dados: bytes, nome: str) -> str:
    """Transcreve áudio em cascata: Space openai/whisper (gradio — o caminho
    comprovado a funcionar da rede do Actions) -> Groq -> HF router."""
    erros: list[str] = []

    # 1º motor: Space público openai/whisper (gradio) COM token HF e rotação —
    # anónimo esgota logo o limite de runs ZeroGPU (era a causa das falhas no Actions)
    for tok in _hf_tokens():
        if not _hf_alive(tok):
            continue
        try:
            def _space_transcribe(t: str | None) -> str:
                from gradio_client import Client, handle_file

                ext = os.path.splitext(nome)[1] or ".ogg"
                tmp = os.path.join(tempfile.gettempdir(), f"whisper_in_{os.getpid()}{ext}")
                with open(tmp, "wb") as fh:
                    fh.write(dados)
                try:
                    cliente = Client("openai/whisper", token=t)
                    resultado = cliente.predict(inputs=handle_file(tmp))
                finally:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                if isinstance(resultado, (list, tuple)) and resultado:
                    resultado = resultado[0]
                return str(resultado).strip()

            texto = await asyncio.to_thread(_space_transcribe, tok)
            if texto:
                return texto
            erros.append("Space: resposta vazia")
        except Exception as e:
            msg = str(e).lower()
            if "quota" in msg or "zerogpu" in msg or "runs limit" in msg or "gpu" in msg:
                _hf_mark_dead(tok)
                erros.append(f"Space: {str(e)[:90]}")
                logger.warning("Whisper Space sem quota (token %s) — tento próximo", (tok or "anon")[:6])
                continue
            erros.append(f"Space: {str(e)[:90]}")
            logger.warning("Whisper Space falhou: %s", str(e)[:140])
            continue

    # 2º motor: Groq (rápido quando a Cloudflare deixa passar)
    if _groq_key():
        try:
            headers = {"Authorization": f"Bearer {_groq_key()}", "User-Agent": GROQ_HEADERS["User-Agent"]}
            async with httpx.AsyncClient(timeout=90) as client:
                resp = await client.post(
                    _WHISPER_URL,
                    headers=headers,
                    files={"file": (nome, dados, _audio_content_type(nome))},
                    data={"model": _WHISPER_MODEL},
                )
                resp.raise_for_status()
                texto = resp.json().get("text", "").strip()
                if texto:
                    return texto
                erros.append("Groq: resposta vazia")
        except Exception as e:
            erros.append(f"Groq: {e}")
            logger.warning("Whisper Groq falhou (%s) — tento Hugging Face", str(e)[:140])
    hf = os.environ.get("HF_TOKEN", "").strip()
    if hf:
        try:
            async with httpx.AsyncClient(timeout=120) as client:
                resp = await client.post(
                    _HF_WHISPER_URL,
                    headers={
                        "Authorization": f"Bearer {hf}",
                        "Content-Type": _audio_content_type(nome),
                    },
                    content=dados,
                )
                resp.raise_for_status()
                texto = (resp.json() or {}).get("text", "").strip()
                if texto:
                    return texto
                erros.append("HF: resposta vazia")
        except Exception as e:
            erros.append(f"HF: {e}")
            logger.warning("Whisper HF falhou: %s", str(e)[:140])
    raise RuntimeError("; ".join(erros) or "nenhum motor de transcrição disponível")


async def _processar_voz(update: Update, context: ContextTypes.DEFAULT_TYPE, modo: str, voz_pedida: str | None) -> None:
    """Fluxo comum: descarrega o áudio → transcreve → responde (texto ou voz)."""
    msg = update.effective_message
    user = update.effective_user
    if user and _rate_limited(user.id):
        await msg.reply_text("⏳ Muitos pedidos seguidos! Espera um pouco.")
        return
    if not _groq_key():
        await msg.reply_text("⚠️ A transcrição de voz precisa da GROQ_API_KEY (não configurada neste ambiente).")
        return
    alvo = msg.reply_to_message or msg
    media = alvo.voice or alvo.audio
    if not media:
        await msg.reply_text(
            "🎙 Envia uma nota de voz e respondo em áudio.\n"
            "Para perguntas por texto, usa /audio <pergunta>."
        )
        return
    if media.file_size and media.file_size > _VOZ_AI_MAX_MB * 1024 * 1024:
        await msg.reply_text(f"📦 Áudio demasiado grande (máx. {_VOZ_AI_MAX_MB} MB).")
        return
    thinking = await msg.reply_text("🎙 A ouvir...")
    try:
        tg_file = await context.bot.get_file(media.file_id)
        dados = bytes(await tg_file.download_as_bytearray())
    except Exception:
        logger.exception("Falha ao descarregar áudio")
        await thinking.edit_text("❌ Não consegui descarregar o teu áudio.")
        return
    try:
        texto = await asyncio.wait_for(
            _transcrever_audio(dados, media.file_name or "voz.ogg"), timeout=240
        )
    except Exception:
        logger.exception("Falha na transcrição Whisper")
        await thinking.edit_text("❌ Não consegui transcrever o áudio agora. Tenta outra vez.")
        return
    if not texto:
        await thinking.edit_text("🤔 Não percebi nada no áudio (silêncio?).")
        return

    # Pesquisa web também no fluxo de voz (reutiliza o motor do /google):
    # a IA usa os resultados se for pergunta; se for anúncio, lê tal e qual.
    try:
        resultados = await _ddg_search(texto, limit=5)
    except Exception:
        logger.exception("Pesquisa falhou no fluxo de voz")
        resultados = []
    try:
        if resultados:
            contexto_web = "\n".join(
                f"[{i + 1}] {t} — {s} (fonte: {u})" for i, (t, u, s) in enumerate(resultados)
            )
            user_content = f"Texto do utilizador: {texto}\n\nResultados da pesquisa:\n{contexto_web}"
        else:
            user_content = f"Texto do utilizador: {texto}"
        resposta = await asyncio.wait_for(
            _groq_chat(GROQ_MODEL, _AUDIO_WEB_SYSTEM, user_content, max_tokens=500), timeout=60
        )
    except Exception:
        logger.exception("IA falhou no fluxo de voz")
        resposta = ""

    if modo == "falar":
        if edge_tts is None or not resposta:
            corpo = f"🗣 {html.escape(texto)}"
            if resposta:
                corpo += f"\n\n🤖 {html.escape(resposta)}"
            await thinking.edit_text(corpo)
            return
        voz = _VOZES_PT.get(voz_pedida or "duarte", _VOZES_PT["duarte"])
        try:
            audio = await asyncio.wait_for(_voz_gerar(resposta, voz), timeout=90)
        except Exception:
            logger.exception("Falha ao gerar voz da resposta")
            audio = None
        if audio:
            nome = "Duarte" if voz.endswith("DuarteNeural") else "Raquel"
            await thinking.delete()
            await msg.reply_voice(
                voice=audio,
                caption=(
                    f"🗣 {html.escape(texto[:150])}\n"
                    f"🤖 {html.escape(resposta[:400])}\n"
                    f"🎙 {nome}"
                ),
                parse_mode=ParseMode.HTML,
            )
            return
        # edge-tts falhou → cai para resposta em texto

    corpo = f"🗣 <b>Disseste:</b>\n<i>{html.escape(texto)}</i>"
    if resposta:
        corpo += f"\n\n🤖 <b>Resposta:</b>\n{html.escape(resposta)}"
    try:
        await thinking.edit_text(corpo, parse_mode=ParseMode.HTML)
    except Exception:
        await thinking.edit_text(corpo)


async def ao_receber_voz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Nota de voz/áudio recebida sem comando: transcreve e responde em voz pt-PT."""
    await _processar_voz(update, context, "falar", None)


# --- /meteo (Open-Meteo) ---

_WMO = {
    0: ("céu limpo", "☀️"), 1: ("sobretudo limpo", "🌤️"), 2: ("parcialmente nublado", "⛅"),
    3: ("encoberto", "☁️"), 45: ("nevoeiro", "🌫️"), 48: ("nevoeiro com geada", "🌫️"),
    51: ("chuvisco leve", "🌦️"), 53: ("chuvisco", "🌦️"), 55: ("chuvisco forte", "🌧️"),
    61: ("chuva fraca", "🌧️"), 63: ("chuva", "🌧️"), 65: ("chuva forte", "🌧️"),
    71: ("neve fraca", "🌨️"), 73: ("neve", "🌨️"), 75: ("neve forte", "❄️"),
    80: ("aguaceiros fracos", "🌦️"), 81: ("aguaceiros", "🌧️"), 82: ("aguaceiros violentos", "⛈️"),
    95: ("trovoada", "⛈️"), 96: ("trovoada com granizo", "⛈️"), 99: ("trovoada forte com granizo", "⛈️"),
}


def _wmo_label(code: int) -> str:
    desc, emoji = _WMO.get(code, ("tempo desconhecido", "🌡️"))
    return f"{emoji} {desc}"


async def cmd_meteo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cidade = " ".join(context.args).strip()
    if not cidade:
        await update.message.reply_text("Como usar:\n`/meteo Lisboa`", parse_mode="Markdown")
        return
    thinking = await update.message.reply_text(f"🌤️ A ver o tempo em {cidade}...")
    try:
        geo = (
            await _http_get(
                "https://geocoding-api.open-meteo.com/v1/search?count=1&language=pt&name=" + urllib.parse.quote(cidade)
            )
        ).json()
        results = geo.get("results") or []
        if not results:
            await thinking.edit_text(f"🔍 Não encontrei a cidade “{html.escape(cidade)}”.")
            return
        place = results[0]
        forecast = (
            await _http_get(
                "https://api.open-meteo.com/v1/forecast?timezone=auto&forecast_days=3"
                f"&latitude={place['latitude']}&longitude={place['longitude']}"
                "&current=temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,weather_code"
                "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code"
            )
        ).json()
    except Exception:
        logger.exception("Falha /meteo")
        await thinking.edit_text("❌ Não consegui obter a meteorologia agora. Tenta outra vez.")
        return

    cur = forecast["current"]
    daily = forecast["daily"]
    nome = place.get("name", cidade)
    pais = place.get("country", "")
    lines = [
        f"🌍 *{html.escape(nome)}*{', ' + html.escape(pais) if pais else ''}",
        f"{html.escape(_wmo_label(int(cur['weather_code'])))}",
        f"🌡️ {cur['temperature_2m']}°C (sente-se {cur['apparent_temperature']}°C)",
        f"💧 Humidade: {cur['relative_humidity_2m']}%  ·  💨 Vento: {cur['wind_speed_10m']} km/h",
        "",
    ]
    for i in range(len(daily["time"])):
        dia = daily["time"][i]
        rotulo = "Hoje" if i == 0 else ("Amanhã" if i == 1 else dia)
        lines.append(
            f"▪️ *{rotulo}*: {daily['temperature_2m_min'][i]}–{daily['temperature_2m_max'][i]}°C, "
            f"{daily['precipitation_probability_max'][i]}% chuva — "
            f"{html.escape(_wmo_label(int(daily['weather_code'][i])))}"
        )
    try:
        await thinking.edit_text("\n".join(lines), parse_mode=ParseMode.HTML)
    except Exception:
        await thinking.edit_text("\n".join(lines))


# --- /youtube ---

async def cmd_youtube(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = " ".join(context.args).strip()
    if not query:
        await update.message.reply_text("Como usar:\n`/youtube tutorial python`", parse_mode="Markdown")
        return
    thinking = await update.message.reply_text("📺 A procurar no YouTube...")
    try:
        results = await _ddg_search(f"site:youtube.com {query}", limit=5)
    except Exception:
        logger.exception("Falha /youtube")
        results = []
    if not results:
        link = "https://www.youtube.com/results?search_query=" + urllib.parse.quote(query)
        await thinking.edit_text(f"🔍 Sem resultados diretos. Pesquisa manual:\n{link}")
        return
    listing = "\n".join(f"▪️ {html.escape(t)}\n   {u}" for t, _, u in results)
    try:
        await thinking.edit_text(f"📺 Resultados para “{html.escape(query)}”:\n\n{listing}", parse_mode=ParseMode.HTML)
    except Exception:
        await thinking.edit_text(f"📺 Resultados para “{query}”:\n\n{listing}")


# --- /crypto (CoinGecko) ---

_CRYPTO_IDS = {
    "btc": "bitcoin", "bitcoin": "bitcoin",
    "eth": "ethereum", "ethereum": "ethereum",
    "sol": "solana", "solana": "solana",
    "ada": "cardano", "cardano": "cardano",
    "doge": "dogecoin", "dogecoin": "dogecoin",
    "xrp": "ripple", "ripple": "ripple",
    "bnb": "binancecoin", "bnb coin": "binancecoin",
    "dot": "polkadot", "polkadot": "polkadot",
    "link": "chainlink", "chainlink": "chainlink",
    "ltc": "litecoin", "litecoin": "litecoin",
    "trx": "tron", "tron": "tron",
    "avax": "avalanche-2", "avalanche": "avalanche-2",
    "xmr": "monero", "monero": "monero",
    "zec": "zcash", "zcash": "zcash",
    "dash": "dash", "dcr": "decred", "decred": "decred",
    "bch": "bitcoin-cash", "bitcoin cash": "bitcoin-cash",
    "etc": "ethereum-classic", "ethereum classic": "ethereum-classic",
    "atom": "cosmos", "cosmos": "cosmos",
    "near": "near", "apt": "aptos", "aptos": "aptos",
    "arb": "arbitrum", "arbitrum": "arbitrum",
    "op": "optimism", "optimism": "optimism",
    "matic": "matic-network", "polygon": "matic-network",
    "mkr": "maker", "maker": "maker",
    "aave": "aave", "uni": "uniswap", "uniswap": "uniswap",
    "shib": "shiba-inu", "shiba": "shiba-inu",
    "pepe": "pepe", "bonk": "bonk",
    "ton": "the-open-network", "toncoin": "the-open-network",
    "icp": "internet-computer",
    "fil": "filecoin", "filecoin": "filecoin",
    "alg": "algorand", "algorand": "algorand",
    "hbar": "hedera-hashgraph", "hedera": "hedera-hashgraph",
    "xlm": "stellar", "stellar": "stellar",
    "vet": "vechain", "vechain": "vechain",
    "sand": "the-sandbox", "mana": "decentraland",
    "usdt": "tether", "tether": "tether",
    "usdc": "usd-coin",
}


def _fmt_price(price: float, moeda: str = "usd") -> str:
    simbolo = "€" if moeda == "eur" else "$"
    if price >= 1000:
        return f"{simbolo}{price:,.0f}"
    if price >= 1:
        return f"{simbolo}{price:,.2f}"
    return f"{simbolo}{price:.6f}"


async def _resolver_coin_id(termo: str) -> tuple[str, str] | None:
    """Resolve qualquer ticker/nome para (id, nome) na CoinGecko (pesquisa na API)."""
    try:
        data = (
            await _http_get(
                "https://api.coingecko.com/api/v3/search?query="
                + urllib.parse.quote(termo)
            )
        ).json()
        moedas = data.get("coins") or []
        escolhida = None
        for moeda in moedas:
            simbolo = (moeda.get("symbol") or "").lower()
            nome = (moeda.get("name") or "").lower()
            if simbolo == termo or nome == termo:
                escolhida = moeda
                break
        if escolhida is None and moedas:
            escolhida = moedas[0]
        if escolhida and escolhida.get("id"):
            return (escolhida["id"], escolhida.get("name") or termo)
        return None
    except Exception:
        logger.exception("Falha na pesquisa da CoinGecko")
        return None


async def cmd_crypto(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    moeda = " ".join(context.args).strip().lower()
    thinking = await update.message.reply_text("🪙 A consultar os preços...")
    try:
        if moeda:
            _hit = _CRYPTO_IDS.get(moeda)
            _res = (_hit, moeda.upper()) if _hit else await _resolver_coin_id(moeda)
            if not _res:
                await thinking.edit_text(
                    f"🤔 Não encontrei “{html.escape(moeda)}”. Tenta: btc, eth, sol, ada, doge, xrp, bnb, xmr, ltc, trx, dot, link — ou o nome de qualquer moeda.",
                    parse_mode=ParseMode.HTML,
                )
                return
            coin_id, nome_exib = _res
            data = (
                await _http_get(
                    f"https://api.coingecko.com/api/v3/simple/price?ids={coin_id}&vs_currencies=usd,eur&include_24hr_change=true"
                )
            ).json()
            entry = data.get(coin_id, {})
            if not entry:
                await thinking.edit_text("❌ Não consegui obter o preço agora.")
                return
            change = entry.get("usd_24h_change")
            tendencia = f" ({'📈 +' if (change or 0) >= 0 else '📉 '}{change:.1f}% 24h)" if change is not None else ""
            texto = (
                f"🪙 <b>{html.escape(nome_exib)}</b>\n"
                f"USD: {_fmt_price(entry.get('usd', 0))}{tendencia}\n"
                f"EUR: {_fmt_price(entry.get('eur', 0), 'eur')}"
            )
        else:
            data = (
                await _http_get(
                    "https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&order=market_cap_desc&per_page=5&page=1"
                )
            ).json()
            lines = ["🪙 <b>Top 5 por capitalização:</b>", ""]
            for coin in data[:5]:
                change = coin.get("price_change_percentage_24h") or 0
                seta = "📈" if change >= 0 else "📉"
                lines.append(
                    f"▪️ {html.escape(coin['name'])} ({coin['symbol'].upper()}): "
                    f"{_fmt_price(coin['current_price'])} {seta} {change:+.1f}%"
                )
            texto = "\n".join(lines)
    except Exception:
        logger.exception("Falha /crypto")
        await thinking.edit_text("❌ Não consegui obter os preços agora. Tenta outra vez.")
        return
    try:
        await thinking.edit_text(texto, parse_mode=ParseMode.HTML)
    except Exception:
        await thinking.edit_text(texto)


# --- /webcams (webcamtaxi.com) ---

_WEBCAMS_JSON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webcams.json")


def _carregar_webcams() -> dict:
    """Carrega webcams.json (cache simples em memória)."""
    global _WEBCAMS_CACHE
    try:
        return _WEBCAMS_CACHE
    except NameError:
        pass
    dados = {}
    try:
        with open(_WEBCAMS_JSON, encoding="utf-8") as fh:
            dados = json.load(fh)
    except Exception:
        logger.exception("Falha ao carregar webcams.json")
    _WEBCAMS_CACHE = dados
    return dados


async def cmd_webcams(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    dados = _carregar_webcams()
    if not dados:
        await update.message.reply_text("❌ Lista de webcams indisponível. Tenta mais tarde.")
        return
    args = " ".join(context.args).strip().lower()
    total = sum(len(i.get("webcams", [])) for i in dados.values())
    if not args:
        linhas = [f"📷 <b>Webcams ao vivo — webcamtaxi.com</b> ({total} em {len(dados)} categorias)", ""]
        for slug, info in dados.items():
            n = len(info.get("webcams", []))
            linhas.append(f"▪️ /webcams {slug} — {info['nome']} ({n})")
        linhas.append("")
        linhas.append("Usa /webcams <categoria> ou /webcams <cidade/local> para pesquisar.")
        texto = "\n".join(linhas)
        try:
            await update.message.reply_text(texto, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        except Exception:
            await update.message.reply_text(texto)
        return
    # categoria exata (slug) ou pesquisa de texto em todas as categorias
    resultados: list[tuple[str, dict]] = []
    slug_direto = args.replace(" ", "-")
    if slug_direto in dados:
        fonte = f"📁 <b>{html.escape(dados[slug_direto]['nome'])}</b> — 12 de {len(dados[slug_direto]['webcams'])}"
        for w in dados[slug_direto]["webcams"][:12]:
            resultados.append((dados[slug_direto]["nome"], w))
    else:
        termos = args.split()
        vistos: set[str] = set()
        for info in dados.values():
            for w in info.get("webcams", []):
                alvo = f"{w['titulo']} {w.get('cidade', '')} {w.get('pais', '')}".lower()
                if all(t in alvo for t in termos) and w["url"] not in vistos:
                    vistos.add(w["url"])
                    resultados.append((info["nome"], w))
        fonte = f"🔎 Pesquisa “{html.escape(args)}” — {len(resultados)} resultados"
    if not resultados:
        await update.message.reply_text(
            f"🤔 Nada encontrado para “{args}”. Usa /webcams para ver as categorias."
        )
        return
    linhas = [fonte, ""]
    for _cat, w in resultados[:12]:
        linhas.append(f"▪️ {html.escape(w['titulo'])}")
        linhas.append(f"   {w['url']}")
    linhas.append("")
    linhas.append("▶️ Clica no link — o preview do Telegram reproduz o live (YouTube).")
    texto = "\n".join(linhas)
    try:
        await update.message.reply_text(texto, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    except Exception:
        await update.message.reply_text(texto)

# --- /opencode (OpenCode local: tarefas de código via Telegram) ---

_OPENCODE_TIMEOUT = 300  # 5 min por tarefa one-shot

# Sessões interativas em memória: user_id -> {"session_id", "time", "prompts"}
# (a continuidade real fica a cargo do OpenCode: cada continuar corre `run --continue`)
_opencode_sessoes: dict[int, dict] = {}

# Modelos free do Zen por ordem de preferência. O catálogo é volátil: quando
# um ID sai do Zen o `opencode run` responde com o erro genérico
# "UnknownError ... err_..." (o mesmo que aparece quando a quota free rebenta),
# por isso validamos contra `opencode models` e, se um modelo falhar, tentamos
# o seguinte da lista (ver `_opencode_executar`).
_OPENCODE_MODELOS_FALLBACK = (
    "opencode/beam-free",
    "opencode/deepseek-v4.1-flash-free",
    "opencode/mimo-v2.6-flash-free",
    "opencode/hy4-flash-free",
    "opencode/longcat-2.5-free",
)

# Catálogo cacheado 10 min: `opencode models` demora ~1-2 s (levanta o serviço
# de fundo do CLI) e não vale a pena repeti-lo a cada comando.
_OPENCODE_CATALOGO_TTL = 600
_opencode_catalogo_cache: dict = {"time": 0.0, "modelos": []}


def _opencode_config_model() -> str | None:
    """Lê o `model` do opencode.json(c) global (respeita OPENCODE_CONFIG*)."""
    candidatos: list[str] = []
    if os.environ.get("OPENCODE_CONFIG"):
        candidatos.append(os.environ["OPENCODE_CONFIG"])
    conf_dir = os.environ.get("OPENCODE_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
        "opencode",
    )
    candidatos += [
        os.path.join(conf_dir, "opencode.jsonc"),
        os.path.join(conf_dir, "opencode.json"),
    ]
    for caminho in candidatos:
        try:
            with open(caminho, encoding="utf-8") as fh:
                bruto = fh.read()
            try:
                dados = json.loads(bruto)  # JSON limpo
            except ValueError:  # JSONC: só remove linhas de comentário e /* */
                dados = json.loads(
                    re.sub(r"^\s*//.*$|/\*.*?\*/", "", bruto, flags=re.S | re.M)
                )
            modelo = (dados or {}).get("model")
            if isinstance(modelo, str) and "/" in modelo:
                return modelo.strip()
        except Exception:
            continue
    return None


def _opencode_catalogo(bin_path: str) -> list[str]:
    """IDs `opencode/...` (modelos free do Zen) aceites pelo CLI agora.

    `opencode models` NÃO aceita argumentos posicionais — `models opencode`
    falha com "Unexpected positional argument" e devolvia sempre lista vazia,
    o que desligava toda a validação de modelos. Filtramos a lista completa.

    Lista vazia = catálogo ilegível (rede/serviço em baixo), não "sem modelos".
    """
    import subprocess as sp

    agora = time.time()
    em_cache = _opencode_catalogo_cache["modelos"]
    if em_cache and agora - float(_opencode_catalogo_cache["time"]) < _OPENCODE_CATALOGO_TTL:
        return list(em_cache)

    modelos: list[str] = []
    # O serviço de fundo pode não arrancar (ex: "Location plugins did not
    # finish activating"); --standalone sobe um servidor privado e resolve.
    for extra in ([], ["--standalone"]):
        try:
            proc = sp.run(
                [bin_path, "models", *extra],
                capture_output=True,
                text=True,
                timeout=90,
                stdin=sp.DEVNULL,
            )
        except Exception:
            continue
        if proc.returncode != 0:
            continue
        modelos = [
            linha.strip()
            for linha in (proc.stdout or "").splitlines()
            if linha.strip().startswith("opencode/")
        ]
        if modelos:
            break

    if modelos:
        _opencode_catalogo_cache["time"] = agora
        _opencode_catalogo_cache["modelos"] = list(modelos)
    return modelos


def _opencode_candidatos(bin_path: str) -> list[str]:
    """Modelos a tentar, por ordem: o configurado (se existir no catálogo),
    os free conhecidos e por fim qualquer free atual do catálogo."""
    disponiveis = _opencode_catalogo(bin_path)
    configurado = _opencode_config_model()
    candidatos: list[str] = []
    # Configurado fora do catálogo = modelo retirado do Zen: não desperdiçar
    # uma tentativa com ele.
    if (
        configurado
        and configurado.startswith("opencode/")
        and (not disponiveis or configurado in disponiveis)
    ):
        candidatos.append(configurado)
    for modelo in _OPENCODE_MODELOS_FALLBACK:
        if modelo not in candidatos and (not disponiveis or modelo in disponiveis):
            candidatos.append(modelo)
    for modelo in disponiveis:  # último recurso: qualquer free que exista agora
        if modelo not in candidatos:
            candidatos.append(modelo)
    return candidatos


def _opencode_model(bin_path: str) -> str | None:
    """Primeiro modelo a tentar (None = sem --model, decide o CLI).

    Modelos de outros fornecedores (ex: anthropic/...) ficam à decisão do CLI.
    """
    configurado = _opencode_config_model()
    if configurado and not configurado.startswith("opencode/"):
        return None
    candidatos = _opencode_candidatos(bin_path)
    return candidatos[0] if candidatos else None


def _opencode_bin() -> str | None:
    """Encontra o binário do OpenCode instalado (None se não existir)."""
    try:
        import shutil

        return shutil.which("opencode")
    except Exception:
        return None


_OPENCODE_TIMEOUT_CODE = 124


def _opencode_run_sync(
    bin_path: str,
    prompt: str,
    cwd: str,
    timeout: int,
    continuar: bool = False,
    modelo: str | None = None,
) -> tuple[int, str, str]:
    """Corre `opencode run <prompt>` (bloqueante — chamar via asyncio.to_thread).

    stdin tem de ficar fechado (DEVNULL): sem TTY o CLI fica à espera.
    continuar=True usa `--continue` para seguir a sessão interativa.
    modelo=None deixa a escolha ao CLI (sem --model).
    """
    import subprocess as sp

    cmd = [bin_path, "run"] + (["--continue"] if continuar else [])
    if modelo:
        cmd += ["--model", modelo]
    cmd += [prompt]
    try:
        proc = sp.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=sp.DEVNULL,
        )
    except sp.TimeoutExpired:
        return _OPENCODE_TIMEOUT_CODE, "", f"a tarefa excedeu {timeout}s"
    return proc.returncode, proc.stdout or "", proc.stderr or ""


async def _opencode_executar(
    prompt: str, cwd: str, timeout: int = _OPENCODE_TIMEOUT, continuar: bool = False
) -> tuple[int, str, str]:
    """Corre `opencode run` tentando os modelos free até um responder.

    O Zen devolve "UnknownError / Unexpected server error" tanto quando o
    modelo configurado foi retirado como quando a quota free rebenta; trocar
    de modelo resolve o primeiro caso, por isso tentamos até 3 candidatos
    dentro do mesmo orçamento de tempo.
    """
    bin_path = _opencode_bin()
    if not bin_path:
        raise RuntimeError("OpenCode não instalado neste ambiente")
    candidatos: list[str | None] = list(_opencode_candidatos(bin_path)) or [None]
    fim = time.time() + timeout
    resultado: tuple[int, str, str] = (1, "", "nenhum modelo free disponível")
    for modelo in candidatos[:3]:
        restante = int(fim - time.time())
        if restante < 30:
            break
        resultado = await asyncio.to_thread(
            _opencode_run_sync, bin_path, prompt, cwd, restante, continuar, modelo
        )
        if resultado[0] == 0:
            return resultado
        texto = (resultado[1] or "") + (resultado[2] or "")
        # Só vale a pena outro modelo nos erros de modelo/servidor do Zen.
        if (
            "Model unavailable" not in texto
            and "UnknownError" not in texto
            and "Unexpected server error" not in texto
        ):
            break
    return resultado


# Escapes de cor (ANSI) que o CLI imprime quando o terminal não é TTY — poluem
# as mensagens do Telegram (ex: "\x1b[91m\x1b[1mError: ...").
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


def _fmt_opencode_out(texto: str, limite: int = 3500) -> str:
    texto = _ANSI_RE.sub("", texto or "").strip() or "(sem saída)"
    # Remove o banner do CLI ("> build · modelo") e linhas vazias iniciais.
    # Atenção: se o texto for SÓ o banner (sem \n), find() devolve -1 e o
    # texto ficaria igual — tem de esvaziar, senão o ciclo nunca termina.
    while texto and (texto.startswith(">") or texto.startswith("\n")):
        if texto.startswith("\n"):
            texto = texto[1:]
        else:
            fim = texto.find("\n")
            texto = texto[fim + 1 :] if fim != -1 else ""
        texto = texto.lstrip("\n")
    texto = texto.strip() or "(sem saída)"
    if len(texto) > limite:
        texto = texto[: limite - 3] + "..."
    return texto


def _fmt_opencode_err(err: str, out: str) -> str:
    """Texto de erro para mostrar: stderr, ou stdout se o stderr for só o banner."""
    detalhe = _fmt_opencode_out(err)
    if detalhe == "(sem saída)":
        detalhe = _fmt_opencode_out(out)
    return detalhe


def _erro_opencode_amigavel(texto: str) -> str:
    """Acrescenta contexto aos erros opacos do Zen."""
    baixo = texto.lower()
    if "unknown error" in baixo or "unexpected server error" in baixo:
        return (
            texto
            + "\n\n🛟 O Zen recusou o pedido. Causas habituais: o modelo free "
            "foi retirado do catálogo ou a quota gratuita esgotou. Tenta outra "
            "vez dentro de uns minutos."
        )
    if "free usage limit" in baixo or "rate limit" in baixo:
        return texto + "\n\n⏳ A quota dos modelos free do Zen esgotou por agora."
    if "model unavailable" in baixo:
        return (
            texto
            + "\n\n🔁 Nenhum dos modelos free conhecidos existe no Zen agora "
            "(`opencode models`)."
        )
    return texto


async def _opencode_ask(pergunta: str, contexto_web: str = "") -> str:
    """Pergunta à IA do OpenCode local (modelo free do Zen validado contra o
    catálogo atual — ver _opencode_model). Opcionalmente recebe resultados
    de pesquisa web para responder com dados atuais."""
    bin_path = _opencode_bin()
    if not bin_path:
        raise RuntimeError("OpenCode não instalado neste ambiente")
    prompt = (
        "Responde em português de Portugal, conciso (máx. 120 palavras), texto simples "
        "sem markdown nem URLs. Se houver RESULTADOS DA PESQUISA WEB abaixo, usa-os "
        "para responder e menciona a fonte principal entre parênteses. "
        "Se os resultados forem irrelevantes, responde do teu conhecimento.\n\n"
        "PERGUNTA: " + pergunta
    )
    if contexto_web:
        prompt += "\n\nRESULTADOS DA PESQUISA WEB:\n" + contexto_web
    rc, out, err = await _opencode_executar(prompt, os.getcwd(), 150)
    if rc != 0:
        raise RuntimeError((err or out or "erro desconhecido")[:200])
    texto = _fmt_opencode_out(out, limite=3900)
    if not texto or texto == "(sem saída)":
        raise RuntimeError("OpenCode respondeu vazio")
    return texto


async def cmd_opencode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Corre uma tarefa única via OpenCode local."""
    prompt = " ".join(context.args).strip()
    if not prompt:
        await update.message.reply_text(
            "🤖 *OpenCode — Modo Rápido*\n\n"
            "Usa: `/opencode <tarefa>`\n\n"
            "Exemplos:\n"
            "• `/opencode lista os ficheiros deste projeto`\n"
            "• `/opencode adiciona testes ao módulo x`\n\n"
            "Sessão interativa: /opencode_iniciar + /opencode_continuar",
            parse_mode="Markdown",
        )
        return
    bin_path = _opencode_bin()
    if not bin_path:
        await update.message.reply_text(
            "⚠️ O *OpenCode* não está instalado neste ambiente.\n"
            "Instala-o (ex: `npm i -g opencode-ai`) e tenta outra vez."
        )
        return
    thinking = await update.message.reply_text("⚡ A executar via OpenCode...")
    try:
        rc, out, err = await _opencode_executar(prompt, os.getcwd(), _OPENCODE_TIMEOUT)
    except Exception as e:
        await thinking.edit_text(f"💥 Erro: {html.escape(str(e))}")
        return
    if rc == 0:
        texto = f"✅ *Resultado:*\n{_fmt_opencode_out(out)}"
    else:
        texto = f"❌ *Erro:*\n{_erro_opencode_amigavel(_fmt_opencode_err(err, out))}"
    try:
        await thinking.edit_text(texto, parse_mode=ParseMode.HTML)
    except Exception:
        await thinking.edit_text(texto)


async def cmd_opencode_iniciar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Marca o início de uma sessão OpenCode contínua (uma por utilizador)."""
    user_id = update.effective_user.id
    if not _opencode_bin():
        await update.message.reply_text(
            "⚠️ O *OpenCode* não está instalado neste ambiente.\n"
            "Instala-o (ex: `bun install -g opencode-ai`) e tenta outra vez."
        )
        return
    _opencode_sessoes.pop(user_id, None)
    session_id = f"tg_{int(time.time())}_{random.randrange(16 ** 8):08x}"
    _opencode_sessoes[user_id] = {"session_id": session_id, "time": time.time(), "prompts": 0}
    await update.message.reply_text(
        f"🔄 *Sessão OpenCode iniciada:* `{session_id}`\n\n"
        "Envia tarefas com /opencode_continuar <prompt>\n"
        "Estado: /opencode_status",
        parse_mode="Markdown",
    )


async def cmd_opencode_continuar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Continua a sessão OpenCode do utilizador (`opencode run --continue`)."""
    prompt = " ".join(context.args).strip()
    if not prompt:
        await update.message.reply_text(
            "📝 Formato: `/opencode_continuar <prompt>`\n"
            "Exemplo: `/opencode_continuar agora adiciona testes`",
            parse_mode="Markdown",
        )
        return
    user_id = update.effective_user.id
    sessao = _opencode_sessoes.get(user_id)
    if not sessao:
        await update.message.reply_text(
            "📋 *Sem sessões ativas.*\nUsa /opencode_iniciar para começar.",
            parse_mode="Markdown",
        )
        return
    bin_path = _opencode_bin()
    if not bin_path:
        await update.message.reply_text("⚠️ O *OpenCode* não está instalado neste ambiente.")
        return
    thinking = await update.message.reply_text("⚡ A continuar a sessão via OpenCode...")
    try:
        rc, out, err = await _opencode_executar(
            prompt, os.getcwd(), _OPENCODE_TIMEOUT, continuar=True
        )
    except asyncio.TimeoutError:
        await thinking.edit_text(
            "⏱ A tarefa excedeu o tempo limite (5 min). Tenta /opencode para tarefas rápidas."
        )
        return
    except Exception as e:
        await thinking.edit_text(f"💥 Erro: {html.escape(str(e))}")
        return
    sessao["prompts"] = sessao.get("prompts", 0) + 1
    sessao["time"] = time.time()
    if rc == 0:
        texto = f"✅ *Resultado ({sessao['prompts']}º da sessão):*\n{_fmt_opencode_out(out)}"
    else:
        texto = f"❌ *Erro:*\n{_erro_opencode_amigavel(_fmt_opencode_err(err, out))}"
    try:
        await thinking.edit_text(texto, parse_mode=ParseMode.HTML)
    except Exception:
        await thinking.edit_text(texto)


async def cmd_opencode_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Mostra o estado da sessão OpenCode do utilizador."""
    sessao = _opencode_sessoes.get(update.effective_user.id)
    if not sessao:
        await update.message.reply_text(
            "📊 *OpenCode — Sem sessões ativas*\n\n"
            "🚀 Modos disponíveis:\n"
            "• /opencode <tarefa> — rápido (one-shot)\n"
            "• /opencode_iniciar + /opencode_continuar — interativo",
            parse_mode="Markdown",
        )
        return
    tempo = int(time.time() - sessao["time"])
    await update.message.reply_text(
        f"📊 *Sessão:* `{sessao['session_id']}`\n"
        f"⏱ Última atividade: {tempo // 60}m {tempo % 60}s atrás\n"
        f"📨 Prompts na sessão: {sessao.get('prompts', 0)}\n"
        "Estado: 🟢 ATIVA (termina se o bot reiniciar)",
        parse_mode="Markdown",
    )


async def _list_web_results(query: str, limit: int) -> list[tuple[str, str, str]]:
    try:
        return await _ddg_search(query, limit=limit)
    except Exception:
        logger.exception("Falha na pesquisa web")
        return []


async def _send_result_listing(update, thinking, header: str, results, empty_msg: str) -> None:
    if not results:
        await thinking.edit_text(empty_msg)
        return
    listing = "\n".join(
        f"▪️ {html.escape(t)}\n   {u}" for t, _, u in results
    )
    try:
        await thinking.edit_text(header + "\n\n" + listing, parse_mode=ParseMode.HTML)
    except Exception:
        await thinking.edit_text(header + "\n\n" + listing)


async def cmd_cinema(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    thinking = await update.message.reply_text("🎬 A procurar filmes em cartaz...")
    try:
        resp = await _http_get("https://filmspot.pt/filmes/", timeout=30)
        html_src = resp.text
    except Exception:
        logger.exception("Falha /cinema")
        html_src = ""
    results: list[tuple[str, str, str]] = []
    # filmspot.pt/filmes: <H2><a href="/filme/..."><span>TITULO</span> <span class="tituloOriginal"><span>ORIG</span></span></a></h2>
    for m in re.finditer(
        r'<h2><a href="(/filme/[^"]+)"[^>]*>(.*?)</a></h2>\s*<p class="zsmall">([^<]*)</p>',
        html_src,
        re.I | re.S,
    ):
        url, inner, info = m.groups()
        sp = re.search(
            r'<span>(.*?)</span>(?:\s*<span class="tituloOriginal"><span>(.*?)</span></span>)?',
            inner,
            re.S,
        )
        if not sp:
            continue
        titulo = html.unescape(sp.group(1)).strip()
        original = html.unescape(sp.group(2)).strip() if sp.group(2) else ""
        # titles may contain stray markup like "</span> / <span>" — normalise
        titulo = re.sub(r"</?span[^>]*>", "", titulo)
        titulo = re.sub(r"\s{2,}", " ", titulo).strip()
        titulo = html.unescape(titulo)
        titulo = titulo + (f" ({original})" if original and original != titulo else "")
        info = html.unescape(info).strip()
        results.append((titulo, f"https://filmspot.pt{url}", info))
        if len(results) >= 25:
            break
    if not results:
        # Fallback: pesquisa web
        results = await _list_web_results("filmes em cartaz cinema Portugal esta semana", limit=25)
    listing = "\n".join(f"🎬 {html.escape(t)}\n   {u}\n   {html.escape(i)}" for t, u, i in results)
    texto = f"🎬 *Filmes em cartaz (filmspot.pt):*\n\n{listing}" if results else "🔍 Não encontrei a lista agora. Tenta outra vez em instantes."
    try:
        await thinking.edit_text(texto, parse_mode=ParseMode.HTML)
    except Exception:
        await thinking.edit_text(texto)


async def cmd_estreias(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    thinking = await update.message.reply_text("🆕 A procurar as estreias da semana...")
    try:
        resp = await _http_get("https://filmspot.pt/estreias/", timeout=30)
        html_src = resp.text
    except Exception:
        logger.exception("Falha /estreias")
        html_src = ""

    results: list[tuple[str, str, str]] = []
    # filmspot.pt/estreias: date headers (<h2 class="estreiasH2">27 de agosto de 2026</h2>)
    # followed by film entries whose titles are <H3><a ...><span>TITULO</span> ...
    entry_pat = re.compile(
        r'<h2 class="estreiasH2[^"]*"[^>]*>(.*?)</h2>'
        r'|<h3><a href="(/filme/[^"]+)"[^>]*>(.*?)</a></h3>\s*<p class="zsmall">([^<]*)</p>',
        re.I | re.S,
    )
    current_date: str | None = None
    for m in entry_pat.finditer(html_src):
        if m.group(1) is not None:
            current_date = html.unescape(m.group(1)).strip()
            continue
        inner = m.group(3)
        sp = re.search(
            r'<span>(.*?)</span>(?:\s*<span class="tituloOriginal"><span>(.*?)</span></span>)?',
            inner,
            re.S,
        )
        if not sp:
            continue
        titulo = html.unescape(sp.group(1)).strip()
        original = html.unescape(sp.group(2)).strip() if sp.group(2) else ""
        # titles may contain stray markup like "</span> / <span>" — normalise
        titulo = re.sub(r"</?span[^>]*>", "", titulo)
        titulo = re.sub(r"\s+/\s+", " / ", titulo).strip()
        titulo = re.sub(r"\s{2,}", " ", titulo)
        titulo = html.unescape(titulo)
        titulo = titulo + (f" ({original})" if original and original != titulo else "")
        info = html.unescape(m.group(4)).strip()
        date_part = f" — estreia: {current_date}" if current_date else ""
        results.append((f"{titulo}{date_part}", f"https://filmspot.pt{m.group(2)}", info))
        if len(results) >= 10:
            break
    if not results:
        results = await _list_web_results("estreias cinema esta semana Portugal", limit=10)
    listing = "\n".join(f"🆕 {html.escape(t)}\n   {u}\n   {html.escape(i)}" for t, u, i in results)
    texto = f"🆕 *Estreias da semana (filmspot.pt):*\n\n{listing}" if results else "🔍 Não encontrei as estreias agora. Tenta outra vez em instantes."
    try:
        await thinking.edit_text(texto, parse_mode=ParseMode.HTML)
    except Exception:
        await thinking.edit_text(texto)


# --- /imdb e /play ---

async def cmd_imdb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = " ".join(context.args).strip()
    if not query:
        await update.message.reply_text("Como usar:\n`/imdb Matrix`", parse_mode="Markdown")
        return
    thinking = await update.message.reply_text("🎞️ A consultar o IMDb...")
    try:
        resp = await _http_get(
            "https://v3.sg.media-imdb.com/suggestion/x/" + urllib.parse.quote(query.lower()) + ".json"
        )
        entries = resp.json().get("d", [])
    except Exception:
        logger.exception("Falha /imdb")
        await thinking.edit_text("❌ Não consegui falar com o IMDb agora. Tenta outra vez.")
        return
    match = next((e for e in entries if e.get("id", "").startswith("tt")), None)
    if not match:
        await thinking.edit_text(f"🔍 Não encontrei “{html.escape(query)}” no IMDb.", parse_mode=ParseMode.HTML)
        return
    tipo = html.escape(str(match.get("q", "")))
    ano = match.get("y", "")
    elenco = html.escape(str(match.get("s", "")))
    titulo = html.escape(str(match.get("l", query)))
    url = f"https://www.imdb.com/title/{match['id']}/"
    texto = f"🎞️ *{titulo}*"
    if ano:
        texto += f" ({ano})"
    if tipo:
        texto += f" — {tipo}"
    if elenco:
        texto += f"\n👥 {elenco}"
    texto += f"\n\n{url}"
    try:
        await thinking.edit_text(texto, parse_mode=ParseMode.HTML)
    except Exception:
        await thinking.edit_text(texto)


async def cmd_play(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    alvo = " ".join(context.args).strip()
    m = re.search(r"tt\d{5,}", alvo)
    if not m:
        await update.message.reply_text(
            "Como usar:\n`/play https://www.imdb.com/title/tt0111161/`\n\n"
            "Cola o URL do IMDb do filme e eu gero o link de streaming.",
            parse_mode="Markdown",
        )
        return
    tt = m.group(0)
    await update.message.reply_text(
        f"▶️ Link de streaming para *{tt}*:\nhttps://imdb.su/title/{tt}/",
        parse_mode="Markdown",
    )


# --- /ipinfo, /ipscan, /iplookup ---

async def _resolve_host(alvo: str) -> str | None:
    try:
        ipaddress.ip_address(alvo)
        return alvo
    except ValueError:
        pass
    try:
        return await asyncio.to_thread(socket.gethostbyname, alvo)
    except OSError:
        return None


async def cmd_ipinfo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    alvo = " ".join(context.args).strip()
    if not alvo:
        await update.message.reply_text("Como usar:\n`/ipinfo 8.8.8.8` ou `/ipinfo exemplo.com`", parse_mode="Markdown")
        return
    thinking = await update.message.reply_text("🛰️ A consultar o IP...")
    ip = await _resolve_host(alvo)
    if not ip:
        await thinking.edit_text(f"🔍 Não consegui resolver “{html.escape(alvo)}”.", parse_mode=ParseMode.HTML)
        return
    try:
        data = (
            await _http_get(
                f"http://ip-api.com/json/{ip}?fields=status,country,regionName,city,zip,lat,lon,timezone,isp,org,as,reverse,query"
            )
        ).json()
    except Exception:
        logger.exception("Falha /ipinfo")
        await thinking.edit_text("❌ Não consegui consultar a base de dados de IPs agora.")
        return
    if data.get("status") != "success":
        await thinking.edit_text(f"🔍 Sem informação para {ip} (IP privado ou reservado?).")
        return
    texto = (
        f"🛰️ *{html.escape(str(data.get('query', ip)))}*\n"
        f"📍 {html.escape(str(data.get('city', '?')))}, {html.escape(str(data.get('regionName', '?')))}, "
        f"{html.escape(str(data.get('country', '?')))} {html.escape(str(data.get('zip', '')))}\n"
        f"🌐 Coordenadas: {data.get('lat', '?')}, {data.get('lon', '?')}\n"
        f"🗺️ <a href=\"https://www.google.com/maps?q={data.get('lat', '')},{data.get('lon', '')}\">Ver no Google Maps</a>\n"
        f"👁️ <a href=\"https://www.google.com/maps/@?api=1&map_action=pano&viewpoint={data.get('lat', '')},{data.get('lon', '')}\">Street View</a>\n"
        f"🕓 Fuso: {html.escape(str(data.get('timezone', '?')))}\n"
        f"🏢 ISP: {html.escape(str(data.get('isp', '?')))}\n"
        f"⚙️ Org: {html.escape(str(data.get('org', '?')))}\n"
        f"🔧 AS: {html.escape(str(data.get('as', '?')))}"
    )
    if data.get("reverse"):
        texto += f"\n↩️ DNS inverso: {html.escape(str(data['reverse']))}"
    if alvo != ip:
        texto = f"🔗 {html.escape(alvo)} → {ip}\n\n" + texto
    try:
        await thinking.edit_text(texto, parse_mode=ParseMode.HTML)
    except Exception:
        await thinking.edit_text(texto)


_COMMON_PORTS = [
    21, 22, 23, 25, 53, 80, 110, 143, 443, 465, 587, 993, 995,
    1433, 1723, 3306, 3389, 5432, 5900, 6379, 8080, 8443, 9200, 27017, 25565,
]


async def _check_port(ip: str, port: int) -> int | None:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout=1.5)
        writer.close()
        return port
    except Exception:
        return None


async def cmd_ipscan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    alvo = " ".join(context.args).strip()
    if not alvo:
        await update.message.reply_text("Como usar:\n`/ipscan 8.8.8.8`", parse_mode="Markdown")
        return
    ip = await _resolve_host(alvo)
    if not ip:
        await update.message.reply_text(f"🔍 Não consegui resolver “{alvo}”.")
        return
    thinking = await update.message.reply_text(
        f"🔎 A analisar {len(_COMMON_PORTS)} portas comuns em {ip}... (pode demorar ~10s)"
    )
    abertas = await asyncio.gather(*(_check_port(ip, p) for p in _COMMON_PORTS))
    abertas = [p for p in abertas if p is not None]
    if abertas:
        lista = ", ".join(str(p) for p in sorted(abertas))
        texto = f"🔓 Portas abertas em {ip}:\n{lista}"
    else:
        texto = f"🔒 Nenhuma das portas comuns está aberta em {ip}."
    texto += "\n\n⚠️ Usa apenas em sistemas que te pertencem ou com autorização."
    await thinking.edit_text(texto)


async def cmd_iplookup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    alvo = " ".join(context.args).strip()
    if not alvo:
        await update.message.reply_text("Como usar:\n`/iplookup 8.8.8.8`", parse_mode="Markdown")
        return
    ip = await _resolve_host(alvo)
    if not ip:
        await update.message.reply_text(f"🔍 Não consegui resolver “{alvo}”.")
        return
    try:
        hostname, aliases, _ = await asyncio.to_thread(socket.gethostbyaddr, ip)
    except OSError:
        await update.message.reply_text(f"🔍 Sem DNS inverso para {ip}.")
        return
    extras = "\n".join(f"▪️ {html.escape(a)}" for a in aliases[:5] if a != hostname)
    texto = f"↩️ DNS inverso de {ip}:\n*{html.escape(hostname)}*"
    if extras:
        texto += "\n\n" + extras
    try:
        await update.message.reply_text(texto, parse_mode=ParseMode.HTML)
    except Exception:
        await update.message.reply_text(texto)


# --- /torrent (TPB via apibay.org + 1337x.pro + predb.me) ---

async def _tpb_search(query: str, limit: int = 5) -> list[tuple[str, str, str]]:
    """ThePirateBay: a página de pesquisa é JS, mas o site expõe a API oficial apibay.org.
    Devolve (titulo, magnet_link, "seeders | leechers | tamanho")."""
    resp = await _http_get(f"https://apibay.org/q.php?q={urllib.parse.quote(query)}&cat=0", timeout=20)
    data = resp.json()
    if isinstance(data, dict):  # {"No results"}
        return []

    def _human_size(n: int) -> str:
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if n < 1024 or unit == "TB":
                return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
            n /= 1024
        return f"{n:.1f} TB"

    results: list[tuple[str, str, str]] = []
    for t in data:
        try:
            tamanho = _human_size(int(t.get("size", 0)))
        except (TypeError, ValueError):
            tamanho = "?"
        magnet = (
            f"magnet:?xt=urn:btih:{t['info_hash']}"
            f"&dn={urllib.parse.quote(t['name'])}"
            "&tr=udp%3A%2F%2Ftracker.opentrackr.org%3A1337%2Fannounce"
            "&tr=udp%3A%2F%2Ftracker.coppersurfer.tk%3A6969%2Fannounce"
            "&tr=udp%3A%2F%2Ftracker.leechers-paradise.org%3A6969"
        )
        results.append(
            (
                t["name"],
                magnet,
                f"👤 {t.get('username', '?')} | 🌱 {t.get('seeders', '?')} | 📦 {tamanho}",
            )
        )
        if len(results) >= limit:
            break
    return results


async def _1337x_search(query: str, limit: int = 5) -> list[tuple[str, str, str]]:
    """1337x.pro: tabela de resultados da pesquisa; magnet fica na página de cada torrent."""
    resp = await _http_get(
        "https://1337x.pro/search/?q=" + urllib.parse.quote(query),
        timeout=20,
    )
    rows: list[tuple[str, str, str, str]] = []  # (url, title, seeders, size)
    for m in re.finditer(r"<tr[^>]*>(.*?)</tr>", resp.text, re.S):
        row = m.group(1)
        ent = re.search(r'<a href="(https://1337x\.pro/torrent/[^"]+)"[^>]*id-text="([^"]*)"', row)
        if not ent:
            continue
        url, title = ent.groups()
        se = re.search(r'<td class="coll-2[^"]*">([^<]*)</td>', row)
        size = re.search(r'<td class="coll-4[^"]*">\s*([^<]+?)\s*</td>', row)
        rows.append((url, html.unescape(title).strip(), se.group(1).strip() if se else "?", size.group(1).strip() if size else "?"))
        if len(rows) >= limit:
            break
    results: list[tuple[str, str, str]] = []
    for url, title, se, size in rows:
        try:
            resp_t = await _http_get(url, timeout=15)
            mg = re.search(r'href="(magnet:\?[^"]+)"', resp_t.text)
        except Exception:
            mg = None
        magnet = html.unescape(mg.group(1)) if mg else url  # fallback: link da página
        results.append((title, magnet, f"🌱 {se} | 📦 {size}"))
    return results


async def cmd_torrent(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    query = " ".join(context.args).strip()
    if not query:
        await update.message.reply_text("Como usar:\n`/torrent ubuntu 22.04`", parse_mode="Markdown")
        return
    if user and _rate_limited(user.id):
        await update.message.reply_text("⏳ Muitas pesquisas seguidas! Espera um pouco.")
        return
    thinking = await update.message.reply_text("🧲 A procurar nos sites de torrents...")

    tpb: list[tuple[str, str, str]] = []
    l337: list[tuple[str, str, str]] = []
    try:
        tpb = await _tpb_search(query, limit=5)
    except Exception:
        logger.exception("Falha /torrent TPB")
    try:
        l337 = await _1337x_search(query, limit=3)
    except Exception:
        logger.exception("Falha /torrent 1337x")

    if not tpb and not l337:
        await thinking.edit_text(
            f"🔍 Não encontrei resultados para “{html.escape(query)}”.\n\n"
            f"🔎 Pesquisa manual:\n"
            f"▪️ https://thepiratebay.org/search/{urllib.parse.quote(query)}/1/99/0\n"
            f"▪️ https://1337x.pro/search/?q={urllib.parse.quote(query)}\n"
            f"▪️ https://predb.me/?search={urllib.parse.quote(query)}",
            parse_mode=ParseMode.HTML,
        )
        return

    sections: list[str] = []
    if tpb:
        listing = "\n\n".join(
            f"🧲 {html.escape(t)}\n   🌱 {i}\n   {u}"
            for t, u, i in tpb
        )
        sections.append(f"<b>☠️ ThePirateBay:</b>\n\n{listing}")
    if l337:
        listing = "\n\n".join(
            f"🧲 {html.escape(t)}\n   🌱 {i}\n   {u[:120]}{'…' if len(u) > 120 else ''}"
            for t, u, i in l337
        )
        sections.append(f"<b>🌀 1337x:</b>\n\n{listing}")
    predb_link = f"🔎 predb.me: https://predb.me/?search={urllib.parse.quote(query)}"
    texto = (
        f"🧲 <b>Resultados para “{html.escape(query)}”:</b>\n\n"
        + "\n\n".join(sections)
        + f"\n\n{predb_link}"
    )
    if len(texto) > 4000:
        texto = texto[:3990] + "…"
    try:
        await thinking.edit_text(texto, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    except Exception:
        await thinking.edit_text(texto, disable_web_page_preview=True)


# --- /download e /mp3 (yt-dlp) ---

TG_FILE_LIMIT = 49 * 1024 * 1024  # bots: 50 MB por ficheiro


def _run_ytdlp(opts: dict) -> dict:
    """Bloqueante — corre em thread via asyncio.to_thread.

    Motor Seal (JunkFood02/Seal): yt-dlp nightly com aria2c como downloader
    externo e runtime JS (deno/node) para os desafios n-sig do YouTube.
    """
    import yt_dlp
    import shutil
    if shutil.which("aria2c"):
        opts.setdefault("external_downloader", {"default": "aria2c"})
        opts.setdefault("external_downloader_args", {"aria2c": ["-c", "-x", "8", "-s", "8", "--console-log-level=warn"]})
    if shutil.which("deno"):
        opts.setdefault("js_runtimes", {"deno": {}})
    elif shutil.which("node"):
        opts.setdefault("js_runtimes", {"node": {}})
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(opts["urls"], download=True)
        return info or {}


def _mvtools_download(url: str, dest_dir: str) -> tuple[str, str] | None:
    """Descarrega ficheiros diretos via mv.tools (url-file-downloader).

    O servidor deles busca a URL com aria2 e devolve um link temporário.
    Fluxo: POST /api/url-downloads {url} → poll GET /api/url-downloads/{id}
    até status COMPLETED → GET /api/url-downloads/{id}/file
    Devolve (caminho, nome_do_ficheiro) ou None.
    """
    if not url.startswith(("http://", "https://")):
        return None
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
        "Referer": "https://mv.tools/tools/url-file-downloader",
        "Origin": "https://mv.tools",
        "Content-Type": "application/json",
    }

    def _req(method: str, u: str, body: dict | None = None) -> dict:
        import urllib.request
        data = json.dumps(body).encode() if body else None
        req = urllib.request.Request(u, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    try:
        task = _req("POST", "https://mv.tools/api/url-downloads", {"url": url})
    except Exception:
        return None
    task_id = task.get("id")
    if not task_id:
        return None

    # poll até COMPLETED/FAILED (máx ~90s)
    status: dict = {}
    for _ in range(30):
        time.sleep(3)
        try:
            status = _req("GET", f"https://mv.tools/api/url-downloads/{task_id}")
        except Exception:
            return None
        if status.get("status") in ("COMPLETED", "FAILED"):
            break
    if status.get("status") != "COMPLETED":
        return None

    file_url = status.get("downloadUrl")
    if not file_url:
        return None
    nome = status.get("fileName") or "ficheiro"
    # sanidade: sem extensão conhecida → não é um ficheiro direto útil
    dest = os.path.join(dest_dir, re.sub(r"[^\w.\- ]", "_", nome)[:80] or "ficheiro")

    import urllib.request
    req = urllib.request.Request(
        "https://mv.tools" + file_url,
        headers={"User-Agent": headers["User-Agent"], "Referer": "https://mv.tools/"},
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as resp, open(dest, "wb") as fh:
            total = 0
            while True:
                bloco = resp.read(65536)
                if not bloco:
                    break
                total += len(bloco)
                if total > TG_FILE_LIMIT:
                    fh.close()
                    os.remove(dest)
                    raise ValueError("mv.tools: ficheiro excede o limite do Telegram")
                fh.write(bloco)
    except Exception:
        if os.path.exists(dest):
            try:
                os.remove(dest)
            except OSError:
                pass
        return None
    if total < 100:
        os.remove(dest)
        return None
    return dest, nome


_YT_VID_RE = re.compile(r"(?:youtu\.be/|youtube\.com/(?:embed/|live/|shorts/)|[?&]v=)([A-Za-z0-9_-]{11})")


def _yt_video_id(url: str) -> str | None:
    m = _YT_VID_RE.search(url)
    return m.group(1) if m else None


def _y2mate_mp3_download(url: str, dest_dir: str, fmt: str = "mp3") -> tuple[str, str] | None:
    """Descarrega MP3 ou MP4 via y2mate.gs (API eta.etacloud.org).

    Fluxo (extraído do y2mate.js do site):
      auth → init (Bearer key) → convert?v=ID&f=FMT (segue redirects)
      → poll progressURL até progress==3 → download do downloadURL
    Devolve (caminho_do_ficheiro, titulo) ou None em caso de falha.
    """
    vid = _yt_video_id(url)
    if not vid:
        return None

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
        "Referer": "https://y2mate.gs/",
        "Origin": "https://y2mate.gs",  # sem Origin o init devolve 403
        "Accept": "application/json",
    }

    # A API passou a exigir api_key no auth — o site injeta-a no HTML (var apiKey='...')
    api_key = "e4b503d6ae10c35b1d3ee822c807d2f5"
    try:
        import urllib.request as _ur
        _req = _ur.Request("https://y2mate.gs/", headers={"User-Agent": headers["User-Agent"]})
        with _ur.urlopen(_req, timeout=20) as _resp:
            _home = _resp.read().decode("utf-8", errors="replace")
        _mk = re.search(r"apiKey\s*=\s*['\"]([0-9a-f]{32})['\"]", _home)
        if _mk:
            api_key = _mk.group(1)
    except Exception:
        pass  # usa a chave conhecida como fallback

    def _get_json(u: str, extra: dict | None = None) -> dict:
        import urllib.request
        h = dict(headers)
        if extra:
            h.update(extra)
        req = urllib.request.Request(u, headers=h)
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    now = int(time.time() * 1000)
    # 1. auth (agora exige api_key — injetada no HTML do site)
    auth = _get_json(f"https://eta.etacloud.org/api/v1/auth?api_key={api_key}&_={now}")
    key = auth.get("key")
    if not key:
        return None
    # 2. init
    init = _get_json(f"https://eta.etacloud.org/api/v1/init?_={int(time.time() * 1000)}", {"Authorization": f"Bearer {key}"})
    convert_url = init.get("convertURL")
    if not convert_url:
        return None
    # 3. convert (segue redirects — o 1.º pedido pode devolver redirect==1)
    step: dict = {}
    u = convert_url
    for _ in range(3):
        step = _get_json(f"{u}&v={vid}&f={fmt}&_={int(time.time() * 1000)}")
        if step.get("redirect") == 1 and step.get("redirectURL"):
            u = step["redirectURL"]
            continue
        break
    if step.get("error"):
        return None
    purl = step.get("progressURL")
    durl = step.get("downloadURL")
    titulo = str(step.get("title") or vid)
    if not durl:
        return None
    # 4. poll progress até 3 (máx ~120s — conversões "frias" demoram mais)
    if purl:
        for _ in range(30):
            time.sleep(4)
            p = _get_json(f"{purl}&_={int(time.time() * 1000)}")
            if p.get("progress") == 3:
                durl = p.get("downloadURL") or durl
                titulo = str(p.get("title") or titulo)
                break
            if p.get("error"):
                return None
        else:
            return None
    # 5. download (usa downloadURL do convert com v/f/r como o site faz)
    import urllib.request
    final_url = f"{durl}&v={vid}&f={fmt}&r=y2mate.gs"
    req = urllib.request.Request(final_url, headers={
        "User-Agent": headers["User-Agent"],
        "Referer": "https://y2mate.gs/",
    })
    dest = os.path.join(dest_dir, f"y2mate.{fmt}")
    with urllib.request.urlopen(req, timeout=120) as resp, open(dest, "wb") as fh:
        total = 0
        while True:
            bloco = resp.read(65536)
            if not bloco:
                break
            total += len(bloco)
            if total > TG_FILE_LIMIT:
                fh.close()
                os.remove(dest)
                raise ValueError("y2mate: ficheiro excede o limite do Telegram")
            fh.write(bloco)
    if total < 10_000:  # menos de 10 KB não é um ficheiro válido
        os.remove(dest)
        return None
    return dest, titulo


def _loader_mp3_download(url: str, dest_dir: str, fmt: str = "mp3") -> tuple[str, str] | None:
    """Descarrega áudio/vídeo do YouTube via loader.to (API video-download-api.com).

    Fluxo: download.php?format=&url=&api= → progress_url (poll até progress==1000)
    → download_url. É uma 2.ª fonte independente do y2mate para o /mp3.
    Devolve (caminho, titulo) ou None em caso de falha.
    """
    import urllib.parse
    import urllib.request

    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    api_key = "dfcb6d76f2f6a9894gjkege8a4ab232222"
    h = {"User-Agent": ua, "Accept": "application/json", "Referer": "https://loader.to/"}

    def _gj(u: str) -> dict:
        req = urllib.request.Request(u, headers=h)
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    q = urllib.parse.quote(url, safe="")
    try:
        r = _gj(f"https://loader.to/ajax/download.php?format={fmt}&url={q}&api={api_key}")
    except Exception:
        return None
    if not r.get("id"):
        return None
    purl = str(r.get("progress_url") or f"https://p.oceansaver.in/ajax/progress.php?id={r['id']}")
    sep = "&" if "?" in purl else "?"
    durl, titulo = "", str(r.get("title") or "")
    for _ in range(30):  # máx ~120s
        time.sleep(4)
        try:
            p = _gj(f"{purl}{sep}_={int(time.time() * 1000)}")
        except Exception:
            continue  # falha transitória de rede/DNS — tenta de novo
        if p.get("progress") == 1000:
            durl = str(p.get("download_url") or "")
            titulo = str(p.get("title") or titulo)
            break
    if not durl:
        return None

    req = urllib.request.Request(durl, headers={"User-Agent": ua, "Referer": "https://loader.to/"})
    dest = os.path.join(dest_dir, f"loader.{fmt}")
    with urllib.request.urlopen(req, timeout=120) as resp, open(dest, "wb") as fh:
        total = 0
        while True:
            bloco = resp.read(65536)
            if not bloco:
                break
            total += len(bloco)
            if total > TG_FILE_LIMIT:
                fh.close()
                os.remove(dest)
                raise ValueError("loader: ficheiro excede o limite do Telegram")
            fh.write(bloco)
    if total < 10_000:
        os.remove(dest)
        return None
    return dest, (titulo or "áudio")


def _cobalt_download(url: str, dest_dir: str, audio_only: bool = False) -> tuple[str, str] | None:
    """Descarrega media via cobalt (instância comunitária co.otomir23.me).

    Multi-plataforma: TikTok, X/Twitter, Instagram, SoundCloud, Bluesky, etc.
    Fluxo: POST {url, downloadMode} → tunnel/redirect → download do media.
    Devolve (caminho, titulo) ou None em caso de falha.
    """
    import urllib.request as _ur

    api = "https://co.otomir23.me/"
    body = json.dumps(
        {"url": url, "filenameStyle": "basic", "downloadMode": "audio" if audio_only else "auto"}
    ).encode("utf-8")
    try:
        req = _ur.Request(
            api,
            data=body,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with _ur.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None
    if data.get("status") not in ("tunnel", "redirect", "local") or not data.get("url"):
        return None

    media_url = data["url"]
    filename = re.sub(r"[^A-Za-z0-9._ -]", "_", str(data.get("filename") or "cobalt_media"))[:80] or "cobalt_media"
    dest = os.path.join(dest_dir, filename)
    total = 0
    try:
        req2 = _ur.Request(media_url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        with _ur.urlopen(req2, timeout=180) as resp, open(dest, "wb") as fh:
            while True:
                bloco = resp.read(65536)
                if not bloco:
                    break
                total += len(bloco)
                if total > TG_FILE_LIMIT:
                    fh.close()
                    os.remove(dest)
                    raise ValueError("cobalt: ficheiro excede o limite do Telegram")
                fh.write(bloco)
    except ValueError:
        raise
    except Exception:
        try:
            os.remove(dest)
        except OSError:
            pass
        return None
    if total < 10_000:
        try:
            os.remove(dest)
        except OSError:
            pass
        return None
    titulo = filename.rsplit(".", 1)[0].replace("_", " ").strip() or "media"
    return dest, titulo


async def _download_and_send(
    update: Update,
    url: str,
    audio_only: bool,
    thinking_msg,
) -> None:
    import tempfile

    tmpdir = tempfile.mkdtemp(prefix="neobot_dl_")
    if audio_only:
        opts = {
            "urls": url,
            "format": "bestaudio/best",
            "postprocessors": [
                {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
            ],
            "outtmpl": os.path.join(tmpdir, "%(title).80s.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "max_filesize": TG_FILE_LIMIT,
            "socket_timeout": 30,
        }
    else:
        opts = {
            "urls": url,
            # vídeo <=720p para caber no limite de 50MB na maioria dos casos
            # YouTube já não serve ficheiros combinados — o ffmpeg junta vídeo+áudio
            "format": "bv*[height<=720][filesize<50M]+ba/b[height<=720]/b[filesize<50M]/b",
            "outtmpl": os.path.join(tmpdir, "%(title).80s.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "max_filesize": TG_FILE_LIMIT,
            "socket_timeout": 30,
        }

    try:
        info = await asyncio.to_thread(_run_ytdlp, opts)
    except Exception as exc:
        logger.exception("Falha /download yt-dlp")
        msg = "❌ Não consegui descarregar deste link."
        if "max-filesize" in str(exc).lower() or "larger" in str(exc).lower():
            msg = "❌ O ficheiro é demasiado grande (limite do Telegram: 50 MB para bots). Tenta /mp3 para só o áudio."
        await thinking_msg.edit_text(msg)
        return

    # encontrar o ficheiro descarregado
    import glob as _glob
    files = _glob.glob(os.path.join(tmpdir, "*"))
    if not files:
        await thinking_msg.edit_text("❌ O download falhou — nenhum ficheiro foi criado.")
        return
    ficheiro = max(files, key=os.path.getsize)
    tamanho = os.path.getsize(ficheiro)
    if tamanho > TG_FILE_LIMIT:
        os.remove(ficheiro)
        await thinking_msg.edit_text(
            "❌ O ficheiro excede 50 MB (limite do Telegram para bots). "
            + ("Tenta `/mp3 <url>` para só o áudio." if not audio_only else "")
        )
        return

    titulo = html.escape(str(info.get("title", "media")))[:120]
    dur = info.get("duration")
    dur_txt = f" · {int(dur // 60)}:{int(dur % 60):02d}" if dur else ""
    plataforma = info.get("extractor_key", "?")

    try:
        if audio_only:
            await update.message.reply_audio(
                audio=open(ficheiro, "rb"),
                title=str(info.get("title", "audio"))[:60],
                performer=str(info.get("uploader", ""))[:60] or None,
                caption=f"🎵 {titulo}{dur_txt}",
                parse_mode=ParseMode.HTML,
            )
        else:
            await update.message.reply_video(
                video=open(ficheiro, "rb"),
                caption=f"🎬 {titulo} · {plataforma}{dur_txt}",
                parse_mode=ParseMode.HTML,
                supports_streaming=True,
            )
        await thinking_msg.delete()
    except Exception:
        logger.exception("Falha ao enviar /download")
        await thinking_msg.edit_text("❌ O download terminou, mas o envio falhou (ficheiro demasiado grande?).")
    finally:
        for f in files:
            try:
                os.remove(f)
            except OSError:
                pass
        try:
            os.rmdir(tmpdir)
        except OSError:
            pass


async def cmd_download(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    url = " ".join(context.args).strip()
    if not url or not url.startswith("http"):
        await update.message.reply_text(
            "Como usar:\n`/download https://youtube.com/watch?v=...`\n\n"
            "Funciona com YouTube, TikTok, Instagram, Twitter/X, Vimeo, etc.\n"
            "💡 Para só o áudio (música): `/mp3 <url>`",
            parse_mode="Markdown",
        )
        return
    user = update.effective_user
    if user and _rate_limited(user.id):
        await update.message.reply_text("⏳ Muitos downloads seguidos! Espera um pouco.")
        return
    thinking = await update.message.reply_text("⬇️ A descarregar... (pode demorar)")

    # 1.º tentativa: y2mate.gs (rápido e fiável para YouTube — MP4 ≤ 50 MB)
    import tempfile
    tmpdir = tempfile.mkdtemp(prefix="neobot_y2v_")
    try:
        resultado = await asyncio.to_thread(_y2mate_mp3_download, url, tmpdir, "mp4")
    except Exception:
        logger.exception("Falha y2mate.gs em /download")
        resultado = None

    if resultado:
        ficheiro, titulo_y2m = resultado
        if os.path.getsize(ficheiro) > TG_FILE_LIMIT:
            try:
                os.remove(ficheiro)
                os.rmdir(tmpdir)
            except OSError:
                pass
            await thinking.edit_text(
                "❌ O vídeo excede o limite de 50 MB do Telegram para bots. Tenta /mp3 para só o áudio."
            )
            return
        titulo = html.escape(titulo_y2m[:120])
        try:
            await update.message.reply_video(
                video=open(ficheiro, "rb"),
                caption=f"🎬 {titulo}",
                parse_mode=ParseMode.HTML,
                supports_streaming=True,
            )
            await thinking.delete()
        except Exception:
            logger.exception("Falha ao enviar vídeo y2mate")
            await thinking.edit_text("❌ O vídeo foi descarregado, mas o envio falhou.")
        finally:
            try:
                os.remove(ficheiro)
                os.rmdir(tmpdir)
            except OSError:
                pass
        return

    # 2.ª tentativa: loader.to (fonte independente para YouTube — MP4 720p)
    try:
        await thinking.edit_text("🔁 A tentar outra fonte de vídeo...")
    except Exception:
        pass
    import tempfile as _tfl
    tmpdir_ld = _tfl.mkdtemp(prefix="neobot_ld_")
    try:
        resultado = await asyncio.to_thread(_loader_mp3_download, url, tmpdir_ld, "720")
    except Exception:
        logger.exception("Falha loader.to em /download")
        resultado = None
    if resultado:
        ficheiro, titulo_ld = resultado
        if os.path.getsize(ficheiro) > TG_FILE_LIMIT:
            try:
                os.remove(ficheiro)
                os.rmdir(tmpdir_ld)
            except OSError:
                pass
            await thinking.edit_text(
                "❌ O vídeo excede o limite de 50 MB do Telegram para bots. Tenta /mp3 para só o áudio."
            )
            return
        titulo = html.escape(titulo_ld[:120])
        try:
            await update.message.reply_video(
                video=open(ficheiro, "rb"),
                caption=f"🎬 {titulo}",
                parse_mode=ParseMode.HTML,
                supports_streaming=True,
            )
            await thinking.delete()
        except Exception:
            logger.exception("Falha ao enviar vídeo loader.to")
            await thinking.edit_text("❌ O vídeo foi descarregado, mas o envio falhou.")
        finally:
            try:
                os.remove(ficheiro)
                os.rmdir(tmpdir_ld)
            except OSError:
                pass
        return

    # 3.ª tentativa: cobalt (TikTok, X/Twitter, Instagram, SoundCloud, Bluesky, etc.)
    import tempfile as _tf
    tmpdir2 = _tf.mkdtemp(prefix="neobot_cb_")
    try:
        resultado = await asyncio.to_thread(_cobalt_download, url, tmpdir2, False)
    except Exception:
        logger.exception("Falha cobalt em /download")
        resultado = None

    if resultado:
        ficheiro, titulo_cb = resultado
        if os.path.getsize(ficheiro) > TG_FILE_LIMIT:
            try:
                os.remove(ficheiro)
                os.rmdir(tmpdir2)
            except OSError:
                pass
            await thinking.edit_text(
                "❌ O ficheiro excede o limite de 50 MB do Telegram para bots. Tenta /mp3 para só o áudio."
            )
            return
        titulo = html.escape(titulo_cb[:120])
        try:
            if ficheiro.lower().endswith(".mp3"):
                await update.message.reply_audio(
                    audio=open(ficheiro, "rb"),
                    title=titulo_cb[:60],
                    caption=f"🎵 {titulo}",
                    parse_mode=ParseMode.HTML,
                )
            else:
                await update.message.reply_video(
                    video=open(ficheiro, "rb"),
                    caption=f"🎬 {titulo}",
                    parse_mode=ParseMode.HTML,
                    supports_streaming=True,
                )
            await thinking.delete()
        except Exception:
            logger.exception("Falha ao enviar ficheiro cobalt")
            await thinking.edit_text("❌ O ficheiro foi descarregado, mas o envio falhou.")
        finally:
            try:
                os.remove(ficheiro)
                os.rmdir(tmpdir2)
            except OSError:
                pass
        return

    # 3.ª tentativa: yt-dlp (YouTube, TikTok, Instagram, X, Vimeo e links diretos)
    await thinking.edit_text("🔁 A tentar pelo yt-dlp...")
    await _download_and_send(update, url, audio_only=False, thinking_msg=thinking)


async def cmd_mp3(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    url = " ".join(context.args).strip()
    if not url or not url.startswith("http"):
        await update.message.reply_text(
            "Como usar:\n`/mp3 https://youtube.com/watch?v=...`\n\n"
            "Extrai o áudio em MP3 de vídeos do YouTube, TikTok, etc.",
            parse_mode="Markdown",
        )
        return
    user = update.effective_user
    if user and _rate_limited(user.id):
        await update.message.reply_text("⏳ Muitos downloads seguidos! Espera um pouco.")
        return
    thinking = await update.message.reply_text("🎵 A extrair o áudio via y2mate... (pode demorar)")

    # 1.º tentativa: y2mate.gs (rápido, sem conversão local)
    import tempfile
    tmpdir = tempfile.mkdtemp(prefix="neobot_y2m_")
    try:
        resultado = await asyncio.to_thread(_y2mate_mp3_download, url, tmpdir)
    except Exception:
        logger.exception("Falha y2mate.gs em /mp3")
        resultado = None

    if resultado:
        ficheiro, titulo_y2m = resultado
        titulo = html.escape(titulo_y2m[:120])
        try:
            await update.message.reply_audio(
                audio=open(ficheiro, "rb"),
                title=titulo_y2m[:60],
                caption=f"🎵 {titulo}",
                parse_mode=ParseMode.HTML,
            )
            await thinking.delete()
        except Exception:
            logger.exception("Falha ao enviar áudio y2mate")
            await thinking.edit_text("❌ O MP3 foi gerado, mas o envio falhou.")
        finally:
            try:
                os.remove(ficheiro)
                os.rmdir(tmpdir)
            except OSError:
                pass
        return

    # 2.ª tentativa: loader.to (fonte independente, robusta para YouTube)
    try:
        await thinking.edit_text("🔁 A tentar outra fonte de áudio...")
    except Exception:
        pass
    tmpdir2 = tempfile.mkdtemp(prefix="neobot_loader_")
    try:
        resultado = await asyncio.to_thread(_loader_mp3_download, url, tmpdir2)
    except Exception:
        logger.exception("Falha loader.to em /mp3")
        resultado = None
    if resultado:
        ficheiro, titulo_ld = resultado
        titulo = html.escape(titulo_ld[:120])
        try:
            await update.message.reply_audio(
                audio=open(ficheiro, "rb"),
                title=titulo_ld[:60],
                caption=f"🎵 {titulo}",
                parse_mode=ParseMode.HTML,
            )
            await thinking.delete()
        except Exception:
            logger.exception("Falha ao enviar áudio loader.to")
            await thinking.edit_text("❌ O MP3 foi gerado, mas o envio falhou.")
        finally:
            try:
                os.remove(ficheiro)
                os.rmdir(tmpdir2)
            except OSError:
                pass
        return

    # 3.ª tentativa: cobalt áudio (TikTok, SoundCloud, X, etc.)
    import tempfile as _tf2
    tmpdir3 = _tf2.mkdtemp(prefix="neobot_cba_")
    try:
        resultado = await asyncio.to_thread(_cobalt_download, url, tmpdir3, True)
    except Exception:
        logger.exception("Falha cobalt em /mp3")
        resultado = None
    if resultado:
        ficheiro, titulo_cb = resultado
        titulo = html.escape(titulo_cb[:120])
        try:
            await update.message.reply_audio(
                audio=open(ficheiro, "rb"),
                title=titulo_cb[:60],
                caption=f"🎵 {titulo}",
                parse_mode=ParseMode.HTML,
            )
            await thinking.delete()
        except Exception:
            logger.exception("Falha ao enviar áudio cobalt")
            await thinking.edit_text("❌ O áudio foi descarregado, mas o envio falhou.")
        finally:
            try:
                os.remove(ficheiro)
                os.rmdir(tmpdir3)
            except OSError:
                pass
        return

    # fallback: yt-dlp (funciona para mais plataformas, mas mais lento)
    await thinking.edit_text("🔁 y2mate não conseguiu — a tentar pelo yt-dlp...")
    await _download_and_send(update, url, audio_only=True, thinking_msg=thinking)


# --- /music (YuE open source + Lyria da Google + MusicGen: geração de música) ---

_GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
_GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
_gemini_cooldown: dict[str, float] = {}  # fonte -> timestamp até quando saltar (após 429)


def _gemini_disponivel(fonte: str) -> bool:
    """False se a última chamada devolveu 429 há menos de 30 min (tier sem quota)."""
    return time.time() >= _gemini_cooldown.get(fonte, 0)


def _quota_err(exc: Exception) -> bool:
    s = str(exc)
    return "429" in s or "quota" in s.lower() or "rate limit" in s.lower()


def _lyria_generate(prompt: str, model: str = "lyria-3-clip-preview") -> tuple[bytes, str | None]:
    """Gera música com o Lyria da Google (o motor por trás do Flow Music / flowmusic.app)
    via Gemini API (Interactions). Bloqueante. Devolve (mp3_bytes, letra_ou_None)."""
    import base64 as _b64
    resp = httpx.post(
        f"{_GEMINI_BASE}/interactions",
        headers={"x-goog-api-key": _GEMINI_KEY, "Content-Type": "application/json"},
        json={"model": model, "input": prompt},
        timeout=600,
    )
    if resp.status_code == 429:
        _gemini_cooldown["lyria"] = time.time() + 1800
    resp.raise_for_status()
    data = resp.json()
    audio_b64 = None
    letra = None
    for step in data.get("steps", []):
        if step.get("type") != "model_output":
            continue
        for block in step.get("content", []):
            if block.get("type") == "audio" and block.get("data"):
                audio_b64 = block["data"]
            elif block.get("type") == "text" and block.get("text") and not letra:
                letra = block["text"]
    if not audio_b64:
        raise RuntimeError("Lyria não devolveu áudio")
    return _b64.b64decode(audio_b64), letra


def _gemini_poll_video(prompt: str, model: str = "veo-3.1-fast-generate-preview") -> str | None:
    """Gera vídeo com o Veo (Google, motor do flow.google) via Gemini API
    (predictLongRunning + polling). Bloqueante. Devolve o URL do MP4 ou None."""
    r = httpx.post(
        f"{_GEMINI_BASE}/models/{model}:predictLongRunning",
        headers={"x-goog-api-key": _GEMINI_KEY, "Content-Type": "application/json"},
        json={"instances": [{"prompt": prompt}]},
        timeout=120,
    )
    if r.status_code == 429:
        _gemini_cooldown["veo"] = time.time() + 1800
    r.raise_for_status()
    op_name = r.json().get("name")
    if not op_name:
        raise RuntimeError("Veo não devolveu operação")
    for _ in range(60):  # até 10 min
        time.sleep(10)
        st = httpx.get(
            f"{_GEMINI_BASE}/{op_name}",
            headers={"x-goog-api-key": _GEMINI_KEY},
            timeout=60,
        )
        st.raise_for_status()
        sj = st.json()
        if sj.get("done"):
            if sj.get("error"):
                raise RuntimeError(f"Veo erro: {sj['error'].get('message', '?')}")
            try:
                uri = sj["response"]["generateVideoResponse"]["generatedSamples"][0]["video"]["uri"]
            except (KeyError, IndexError):
                raise RuntimeError("Veo devolveu resposta sem vídeo")
            dl = httpx.get(
                uri, headers={"x-goog-api-key": _GEMINI_KEY},
                timeout=300, follow_redirects=True,
            )
            dl.raise_for_status()
            return dl.content
    raise RuntimeError("Veo timeout (10 min)")


YUE_SPACE = "mrfakename/yue2-3b"                          # YuE (open source): música cantada
WAN_SPACE = "Saravutw/WAN2.2_I2V_LIGHTNING_4-8step_custom" # Wan2.2 Lightning (open source): vídeo
HF_TOKEN_ENV = os.environ.get("HF_TOKEN", "").strip()
_hf_dead_day: dict[str, int] = {}   # token -> dia em que ficou sem quota (ZeroGPU é diária)


def _hf_tokens() -> list[str | None]:
    """Tokens HF utilizáveis: principal + extras (secret NEOBOT_HF_TOKENS, separados por vírgula).
    Cada conta gratuita tem quota ZeroGPU própria — a rotação multiplica a capacidade."""
    toks: list[str | None] = []
    if HF_TOKEN_ENV:
        toks.append(HF_TOKEN_ENV)
    for t in os.environ.get("NEOBOT_HF_TOKENS", "").split(","):
        t = t.strip()
        if t:
            toks.append(t)
    return toks or [None]


def _hf_alive(tok: str | None) -> bool:
    """False se este token ficou sem quota no dia corrente."""
    return _hf_dead_day.get(tok or "", -1) != time.gmtime().tm_yday


def _hf_mark_dead(tok: str | None) -> None:
    _hf_dead_day[tok or ""] = time.gmtime().tm_yday

# 1 pedido por utilizador a cada 10 min — a quota ZeroGPU é limitada
_music_last: dict[int, float] = {}


def _yue_generate(style: str, lyrics: str) -> str:
    """Bloqueante — gera a música cantada no Space YuE (open source), com rotação
    de tokens HF para multiplicar a quota ZeroGPU diária.

    Devolve o caminho local do MP3 ou levanta exceção.
    """
    from gradio_client import Client
    ultimo_erro: Exception | None = None
    for tok in _hf_tokens():
        if not _hf_alive(tok):
            continue
        try:
            c = Client(YUE_SPACE, token=tok, verbose=False,
                       httpx_kwargs={"timeout": 180})
            r = c.predict(
                style=(style or "pop song with modern production")[:300],
                lyrics=lyrics,
                planning_mode="off",      # sem planeamento LM (mais rápido, menos GPU)
                render_quality=16,        # 16 = rápido / 32 = máxima qualidade
                seed=random.randint(1, 999999),
                api_name="/generate_song",
            )
            mp3 = r[0] if isinstance(r, (tuple, list)) and r else None
            if not mp3 or not os.path.exists(str(mp3)):
                raise RuntimeError("YuE não devolveu áudio")
            return str(mp3)
        except Exception as exc:
            if "quota" in str(exc).lower() or "gpu duration" in str(exc).lower():
                _hf_mark_dead(tok)
                ultimo_erro = exc
                continue
            raise
    if ultimo_erro:
        raise ultimo_erro
    raise RuntimeError("Sem quota ZeroGPU disponível hoje (todas as contas HF esgotadas)")


def _run_wan(image_path: str, prompt: str) -> str:
    """Bloqueante — anima uma imagem com Wan2.2 I2V Lightning (open source, 4 passos),
    com rotação de tokens HF.

    Devolve o caminho local do MP4 ou levanta exceção.
    """
    from gradio_client import Client, handle_file
    ultimo_erro: Exception | None = None
    for tok in _hf_tokens():
        if not _hf_alive(tok):
            continue
        try:
            c = Client(WAN_SPACE, token=tok, verbose=False,
                       httpx_kwargs={"timeout": 240})
            r = c.predict(
                input_image=handle_file(image_path),
                last_image=handle_file(image_path),   # 1.º frame = último → vídeo em loop
                prompt=(prompt or "high quality, cinematic motion, smooth animation")[:400],
                steps=4,
                negative_prompt="blurry, low quality, chaotic, deformed, watermark, shaky camera",
                duration_seconds=3.5,
                guidance_scale=1, guidance_scale_2=1,
                seed=random.randint(1, 999999),
                randomize_seed=True,
                quality=5,
                scheduler="FlowMatchEulerDiscrete",
                flow_shift=3.0,
                frame_multiplier=16,
                safe_mode=False,
                video_component=None,
                api_name="/generate_video",
            )
            vid = r[1] if isinstance(r, (tuple, list)) and len(r) > 1 else None
            if not vid or not os.path.exists(str(vid)):
                raise RuntimeError("Wan não devolveu vídeo")
            return str(vid)
        except Exception as exc:
            if "quota" in str(exc).lower() or "gpu duration" in str(exc).lower():
                _hf_mark_dead(tok)
                ultimo_erro = exc
                continue
            raise
    if ultimo_erro:
        raise ultimo_erro
    raise RuntimeError("Sem quota ZeroGPU disponível hoje (todas as contas HF esgotadas)")


def _ace_generate(style: str, lyrics: str, duracao: float) -> str:
    """Bloqueante — gera música cantada no ACE-Step v1 (open source; conta para a
    quota ZeroGPU mas gasta ~25-60s por música, muito menos que o YuE).
    Rotação de tokens HF como no YuE. Devolve o caminho local do ficheiro."""
    from gradio_client import Client
    ultimo_erro: Exception | None = None
    for tok in _hf_tokens():
        if not _hf_alive(tok):
            continue
        try:
            c = Client("ACE-Step/ACE-Step", token=tok, verbose=False,
                       httpx_kwargs={"timeout": 600})
            r = c.predict(
                audio_duration=float(duracao),
                prompt=style[:400],
                lyrics=lyrics,
                infer_step=27,               # ~23s de geração; 60 = máxima qualidade
                guidance_scale=15.0,
                scheduler_type="euler",
                cfg_type="apg",
                omega_scale=10.0,
                manual_seeds=None,
                guidance_interval=0.5,
                guidance_interval_decay=0.0,
                min_guidance_scale=3.0,
                use_erg_tag=True,
                use_erg_lyric=False,
                use_erg_diffusion=True,
                oss_steps=None,
                guidance_scale_text=0.0,
                guidance_scale_lyric=0.0,
                audio2audio_enable=False,
                ref_audio_strength=0.5,
                ref_audio_input=None,
                lora_name_or_path="none",
                api_name="/__call__",
            )
            a = r[0] if isinstance(r, (tuple, list)) and r else r
            p = str(a[0]) if isinstance(a, (list, tuple)) and a else str(a)
            if not p or not os.path.exists(p):
                raise RuntimeError("ACE-Step não devolveu áudio")
            return p
        except Exception as exc:
            if "quota" in str(exc).lower() or "gpu duration" in str(exc).lower():
                _hf_mark_dead(tok)
                ultimo_erro = exc
                continue
            raise
    if ultimo_erro:
        raise ultimo_erro
    raise RuntimeError("Sem quota ZeroGPU disponível hoje (todas as contas HF esgotadas)")


async def _music_enviar(
    update: Update,
    thinking,
    caminho: str,
    motor: str,
    tema: str,
    style: str = "",
    nota: str | None = None,
) -> bool:
    """Envia o áudio gerado pelo /music — fonte única de todos os motores.

    Fecha a mensagem de estado e devolve True se o áudio seguiu. Não apaga
    ficheiros: quem chama trata dos temporários.
    """
    try:
        if not caminho or not os.path.isfile(caminho):
            await thinking.edit_text("❌ A música foi gerada mas o ficheiro desapareceu.")
            return False
        if os.path.getsize(caminho) > TG_FILE_LIMIT:
            await thinking.edit_text("✅ Música gerada, mas o ficheiro excede 50 MB.")
            return False
        linhas = [f"🎼 {html.escape(tema[:60])}"]
        if style:
            linhas.append(f"🎚 {html.escape(style[:100])}")
        linhas += ["", nota or f"🤖 {motor} (open source)"]
        await update.message.reply_audio(
            audio=open(caminho, "rb"),
            title=tema[:60],
            performer=f"NEOBOT · {motor}",
            caption="\n".join(linhas),
            parse_mode=ParseMode.HTML,
        )
        await thinking.delete()
        return True
    except Exception:
        logger.exception("Falha ao enviar /music (%s)", motor)
        try:
            await thinking.edit_text("❌ A música foi gerada mas o envio falhou. Tenta outra vez.")
        except Exception:
            pass
        return False


async def cmd_music(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    tema = " ".join(context.args).strip()
    if not tema:
        await update.message.reply_text(
            "Como usar:\n`/music <tema ou descrição da música>`\n\n"
            "Exemplos:\n"
            "· `/music uma balada sobre saudade de Lisboa`\n"
            "· `/music rap engraçado sobre exames`\n\n"
            "🤖 A música é gerada pelo ACE-Step (modelo open source que canta a letra "
            "escrita pela IA), com YuE em alternativa e MusicGen (AudioCraft) como "
            "instrumental local até 30 s. Pode demorar 1-3 minutos.",
            parse_mode="Markdown",
        )
        return
    user = update.effective_user
    if user:
        agora = time.time()
        ultimo = _music_last.get(user.id, 0)
        if agora - ultimo < 120:
            falta = int(120 - (agora - ultimo))
            await update.message.reply_text(
                f"⏳ Acabaste de gerar uma música — espera {falta}s para outra (a fila é partilhada)."
            )
            return
        _music_last[user.id] = agora

    thinking = await update.message.reply_text(
        "🎼 A escrever a letra com a IA... (depois gero a música — pode demorar 1-2 min)"
    )

    # ── Fonte primária: Lyria (Google — o motor por trás do Flow Music / flowmusic.app) ──
    if _GEMINI_KEY and _gemini_disponivel("lyria"):
        try:
            await thinking.edit_text(
                "🎵 A gerar a música com o Lyria da Google (motor do Flow Music)... "
                "pode demorar 2-4 minutos"
            )
            audio_lyria, letra_lyria = await asyncio.to_thread(
                _lyria_generate,
                f"Cria uma música original cantada em português de Portugal sobre: {tema}. "
                "Estrutura completa com versos, refrão e ponte. Produção musical moderna.",
            )
            tmpdir_m = tempfile.mkdtemp(prefix="neobot_lyria_")
            dest_m = os.path.join(tmpdir_m, "neobot_lyria.mp3")
            with open(dest_m, "wb") as fh:
                fh.write(audio_lyria)
            await _music_enviar(
                update, thinking, dest_m, "Lyria (Google)", tema,
                nota="🤖 Lyria · Google Flow Music",
            )
            try:
                os.remove(dest_m)
                os.rmdir(tmpdir_m)
            except OSError:
                pass
            return
        except Exception:
            logger.exception("Lyria falhou em /music — uso o YuE")
            try:
                await thinking.edit_text(
                    "🔄 O Lyria da Google não respondeu — a gerar pelo motor alternativo "
                    "(letra com IA + YuE)..."
                )
            except Exception:
                pass

    # 1) A letra sai de um LLM NÃO-raciocinador (o gpt-oss 'pensa' e esvazia os tokens);
    # llama-3.3-70b-versatile responde letra completa no primeiro try.
    system = (
        "Escreve a letra completa de uma canção original em português de Portugal. "
        "Usa EXATAMENTE este formato com tags em inglês e versos curtos (2-4 linhas cada): "
        "[intro]\n[verse]\n...\n[chorus]\n...\n[verse]\n...\n[chorus]\n...\n[bridge]\n...\n[chorus]\n[outro]\n "
        "A letra deve ter no máximo 24 linhas no total. Não incluas nenhum outro texto, títulos ou comentários."
    )
    user_prompt = (
        f"Tema/pedido: {tema}\n\n"
        "Responde também, na 1.ª linha antes da letra, uma descrição curta do estilo musical "
        "em inglês no formato exato: STYLE: <descrição em inglês com género, ritmo e instrumentos>"
    )
    letra = ""
    style = ""
    for modelo_letra in ("qwen/qwen3.8-27b", GROQ_MODEL):
        try:
            raw = await _groq_chat(modelo_letra, system, user_prompt, max_tokens=900)
        except Exception:
            logger.exception("Groq falhou em /music (%s)", modelo_letra)
            continue
        m = re.search(r"STYLE:\s*(.+)", raw)
        style_cand = m.group(1).strip()[:200] if m else ""
        letra_cand = (raw[m.end():] if m else raw)
        letra_cand = re.sub(r"\n{3,}", "\n\n", letra_cand).strip()
        # limpa raciocínio <think>...</think> se algum modelo o incluir
        letra_cand = re.sub(r"<[a-z_]+>.*?</[a-z_]+>", "", letra_cand, flags=re.S).strip()
        if letra_cand and len(letra_cand.splitlines()) >= 4:
            letra, style = letra_cand, style_cand
            break
    if not style:
        style = "upbeat pop song with synth and energetic drums, catchy vocals"
    if not letra:
        await thinking.edit_text("❌ Não consegui escrever a letra agora (a IA de texto não respondeu). Tenta outra vez.")
        return

    # Duração adaptativa (mais curta = menos quota ZeroGPU por música)
    n_linhas = len(letra.splitlines())
    duracao = 30.0 if n_linhas <= 12 else 38.0 if n_linhas <= 20 else 45.0

    await thinking.edit_text(
        f"🎵 Letra pronta ({n_linhas} linhas)!\n🎚 Estilo: {style[:100]}\n\n"
        f"🎹 A gerar ~{duracao:.0f}s de música com o ACE-Step (open source, canta a letra)... (1-3 minutos)"
    )

    # 2) ACE-Step primeiro (quota zero-a10g folgada); YuE de fallback
    import tempfile as _tfd
    tmpdir = _tfd.mkdtemp(prefix="neobot_music_")
    dest = ""
    motor = "ACE-Step"
    try:
        dest = await asyncio.to_thread(_ace_generate, style, letra, duracao)
    except Exception as exc_ace:
        logger.warning("ACE-Step falhou em /music: %s", str(exc_ace)[:200])
        try:
            await thinking.edit_text(
                "🔄 O ACE-Step não respondeu — a gerar pelo YuE (motor alternativo)..."
            )
        except Exception:
            pass
        motor = "YuE"
        try:
            dest = await asyncio.to_thread(_yue_generate, style, letra)
        except Exception as exc:
            logger.exception("YuE também falhou em /music")
            if "quota" in str(exc).lower() or "GPU" in str(exc):
                await thinking.edit_text(
                "⏳ GPU gratuita esgotada — a gerar uma versão instrumental na CPU do servidor "
                "(MusicGen, pode demorar até 5 min)..."
            )
            mg = await asyncio.to_thread(
                _musicgen_fallback, f"{style}. Instrumental, sem voz. Tema: {tema}", tmpdir, 30
            )
            if mg:
                try:
                    await _music_enviar(
                        update, thinking, mg, "MusicGen", tema, style,
                        nota=(
                            "🤖 Instrumental gerado localmente pelo MusicGen (AudioCraft), "
                            "até 30 s. A versão cantada volta quando a GPU gratuita repuser."
                        ),
                    )
                finally:
                    try:
                        os.remove(mg)
                    except OSError:
                        pass
                return
            await thinking.edit_text(
                "⏳ A quota de GPU esgotou-se e o fallback instrumental também não conseguiu correr. "
                "Tenta outra vez mais tarde (a quota repõe-se em ~24h)."
            )
        else:
            # O YuE funcionou: envia já — este ramo está dentro do except do ACE-Step,
            # por isso não chega ao envio final (antes mostrava erro e perdia a música).
            await _music_enviar(update, thinking, dest, "YuE", tema, style)
            try:
                os.remove(dest)
            except OSError:
                pass
            try:
                os.rmdir(tmpdir)
            except OSError:
                pass
        return

    # 3) enviar (o motor já devolve o ficheiro local)
    try:
        await _music_enviar(update, thinking, dest, motor, tema, style)
    finally:
        if dest:
            try:
                os.remove(dest)
            except OSError:
                pass
        try:
            os.rmdir(tmpdir)
        except OSError:
            pass


# --- /video (texto→vídeo e imagem→vídeo via LTX/Wan) ---

VIDEO_NEGATIVE = "worst quality, inconsistent motion, blurry, jittery, distorted"


_MUSICGEN_CACHE: dict = {"modelo": None, "model": None}


def _musicgen_audiocraft(prompt: str, out_dir: str, segundos: int = 30) -> str | None:
    """MusicGen via AudioCraft, no próprio processo (CPU ou GPU local, sem quota).

    Só corre se a biblioteca estiver instalada (`pip install audiocraft torch`);
    o modelo escolhe-se em MUSICGEN_MODEL. Devolve o caminho do WAV ou None.
    """
    modelo_nome = os.environ.get("MUSICGEN_MODEL", "").strip() or "facebook/musicgen-small"
    try:
        from audiocraft.models import MusicGen
    except ImportError:
        logger.info("/music: audiocraft não instalado — motor MusicGen local saltado")
        return None
    try:
        if _MUSICGEN_CACHE["modelo"] != modelo_nome:
            _MUSICGEN_CACHE.update(
                modelo=modelo_nome, model=MusicGen.get_pretrained(modelo_nome)
            )
            logger.info("/music: MusicGen carregou %s", modelo_nome)
        modelo = _MUSICGEN_CACHE["model"]
        # O MusicGen faz clipes de ~30 s no máximo; abaixo de 5 s não vale a pena.
        modelo.set_generation_params(duration=max(5, min(int(segundos), 30)))
        wav = modelo.generate([prompt[:400]])
    except Exception as exc:
        logger.warning("MusicGen falhou: %s: %s", type(exc).__name__, str(exc)[:200])
        return None
    destino = os.path.join(out_dir, "neobot_musicgen.wav")
    try:
        import torchaudio

        torchaudio.save(destino, wav[0].cpu(), modelo.sample_rate)
    except Exception:
        try:  # alternativa oficial do AudioCraft (precisa de ffmpeg)
            from audiocraft.data.audio import audio_write

            audio_write(destino[:-4], wav[0].cpu(), modelo.sample_rate, strategy="loudness")
        except Exception:
            logger.exception("MusicGen: não consegui gravar o áudio")
            return None
    return destino if os.path.isfile(destino) else None


def _musicgen_fallback(prompt: str, out_dir: str, segundos: int = 30) -> str | None:
    """Fallback do /music: MusicGen (Meta/AudioCraft) — primeiro a biblioteca no
    processo, e só se não estiver instalada o CLI do pacote. Sem ZeroGPU, sem quota.
    Gera música instrumental. Devolve o caminho do áudio ou None."""
    destino = _musicgen_audiocraft(prompt, out_dir, segundos)
    if destino:
        return destino

    import shutil as _sh
    import subprocess as sp

    py = _sh.which("python") or "python"
    duracao = str(max(5, min(int(segundos), 30)))
    candidatos = [
        [py, "-m", "audiocraft.generate", "--model", "facebook/musicgen-small",
         "--texts", prompt, "--duration", duracao, "--output-dir", out_dir],
        [py, "-m", "supra.engine.cli", "/generate", "--texts", prompt,
         "--duration", duracao, "--output-dir", out_dir],
    ]
    env = {**os.environ, "PYTORCH_JIT": "0"}
    for cmd in candidatos:
        try:
            r = sp.run(cmd, capture_output=True, text=True, timeout=540, env=env)
        except (sp.TimeoutExpired, FileNotFoundError, OSError):
            continue
        if r.returncode != 0:
            logger.debug("MusicGen cmd falhou (%s): %s", cmd[2], r.stderr[-300:] if r.stderr else "?")
            continue
        for root, _dirs, files in os.walk(out_dir):
            for f in files:
                if f.lower().endswith((".mp3", ".wav", ".flac")):
                    return os.path.join(root, f)
    logger.error("MusicGen fallback não produziu áudio")
    return None


def _kenburns_video(image_path: str, out_path: str, segundos: int = 8, size: str = "720x720") -> bool:
    """Fallback do /video: efeito Ken Burns (zoom lento cinematográfico) com ffmpeg —
    CPU pura, sem quota nenhuma. A imagem 'ganha vida' com movimento de câmara."""
    import subprocess as sp
    w, h = size.split("x")
    frames = segundos * 24
    try:
        r = sp.run(
            ["ffmpeg", "-y", "-loglevel", "error",
             "-loop", "1", "-i", image_path,
             "-vf", (
                 f"scale={int(w)*2}:-2,"
                 f"zoompan=z='min(zoom+0.0013,1.3)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                 f"d={frames}:s={size}:fps=24"
             ),
             "-t", str(segundos),
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast",
             "-movflags", "+faststart",
             out_path],
            capture_output=True, text=True, timeout=240,
        )
        ok = r.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 1000
        if not ok:
            logger.error("Ken Burns falhou: %s", r.stderr[-300:] if r.stderr else "?")
        return ok
    except (sp.TimeoutExpired, FileNotFoundError, OSError):
        logger.exception("Ken Burns: ffmpeg indisponível ou timeout")
        return False


def _hf_token_from_env() -> str | None:
    tok = os.environ.get("HF_TOKEN")
    if tok:
        return tok
    try:
        env = open(".env", encoding="utf-8").read()
    except OSError:
        return None
    for line in env.splitlines():
        if line.startswith("HF_TOKEN="):
            return line.split("=", 1)[1].strip() or None
    return None


def _download_video_payload(url: str, timeout_s: int = 90) -> bytes | None:
    """Descarrega o vídeo gerado (url do FileData do Gradio)."""
    try:
        resp = httpx.get(url, timeout=timeout_s, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        return resp.content
    except Exception:
        logger.exception("Falha ao descarregar vídeo gerado: %s", url)
        return None


def _run_ltx(
    prompt: str,
    image_path: str | None = None,
    duration: float = 3.0,
    height: float = 512,
    width: float = 704,
) -> tuple[bytes, str] | None:
    """Gera vídeo com o Space LTX-Video destilado (texto→vídeo ou imagem→vídeo).
    Devolve (bytes_do_video, url) ou None."""
    try:
        from gradio_client import Client, handle_file
    except ImportError:
        logger.error("gradio_client não instalado")
        return None
    tok = _hf_token_from_env()
    client = Client("Lightricks/ltx-video-distilled", token=tok, verbose=False)
    api = "/image_to_video" if image_path else "/text_to_video"
    common = dict(
        prompt=prompt,
        negative_prompt=VIDEO_NEGATIVE,
        height_ui=height,
        width_ui=width,
        mode="image-to-video" if image_path else "text-to-video",
        duration_ui=duration,
        ui_frames_to_use=9,
        seed_ui=42,
        randomize_seed=True,
        ui_guidance_scale=3.0,
        improve_texture_flag=False,
    )
    if image_path:
        common["input_image_filepath"] = handle_file(image_path)
    result = client.predict(**common, api_name=api)
    vid = result[0]["video"] if isinstance(result, (tuple, list)) else result["video"]
    if isinstance(vid, dict):  # formato antigo: url remoto
        video_url = vid.get("url", "")
        payload = _download_video_payload(video_url)
    elif vid and os.path.exists(str(vid)):  # formato atual: ficheiro já descarregado
        video_url = str(vid)
        with open(video_url, "rb") as fh:
            payload = fh.read()
    else:
        return None
    if not payload:
        return None
    return payload, video_url


# --- /video, 1.º motor: HF Inference Providers (Wan2.2, créditos HF, sem filas) ---

_HF_T2V_MODEL = "Wan-AI/Wan2.2-TI2V-5B"   # texto→vídeo: 1280x704@24fps ~3.5s, rápido
_HF_I2V_MODEL = "Wan-AI/Wan2.2-I2V-A14B"  # imagem→vídeo: qualidade máxima (MoE)
_hf_client_video = None


def _hf_video_client():
    global _hf_client_video
    if _hf_client_video is None:
        tok = _hf_token_from_env()
        if not tok:
            return None
        try:
            from huggingface_hub import AsyncInferenceClient
        except ImportError:
            return None
        _hf_client_video = AsyncInferenceClient(token=tok, provider="auto")
    return _hf_client_video


async def _hf_t2v(prompt: str) -> bytes | None:
    """Texto→vídeo com o Wan2.2-TI2V-5B via HF Inference Providers.
    Gasta créditos HF; devolve None (→ motores gratuitos) se falharem."""
    client = _hf_video_client()
    if client is None:
        return None
    try:
        return await asyncio.wait_for(
            client.text_to_video(
                prompt[:800], model=_HF_T2V_MODEL, negative_prompt=VIDEO_NEGATIVE,
            ), timeout=300)
    except Exception as exc:
        logger.warning("HF T2V falhou: %s: %s", type(exc).__name__, str(exc)[:160])
        return None


async def _hf_i2v(image_path: str, prompt: str) -> bytes | None:
    """Imagem→vídeo com o Wan2.2-I2V-A14B via HF Inference Providers."""
    client = _hf_video_client()
    if client is None:
        return None
    try:
        with open(image_path, "rb") as fh:
            dados = fh.read()
        return await asyncio.wait_for(
            client.image_to_video(
                dados, model=_HF_I2V_MODEL,
                prompt=(prompt or "cinematic motion, smooth animation")[:400],
            ), timeout=300)
    except Exception as exc:
        logger.warning("HF I2V falhou: %s: %s", type(exc).__name__, str(exc)[:160])
        return None


_VIDEO_PROMPT_SYSTEM = (
    "You translate short video descriptions into vivid English prompts for an AI text-to-video model "
    "(LTX-Video / Wan). If the input is already in English, lightly enrich it with cinematic details "
    "(lighting, camera, motion). Keep it ONE sentence, under 60 words, output ONLY the English prompt."
)


async def _video_prompt_en(texto: str) -> str:
    """Traduz/enriquece a descrição para inglês — o LTX/Wan seguem mal outros idiomas.
    Se a IA falhar, devolve o texto original (melhor que bloquear o comando)."""
    if not _groq_key():
        return texto
    try:
        r = await asyncio.wait_for(
            _groq_chat(GROQ_MODEL, _VIDEO_PROMPT_SYSTEM, texto[:500], max_tokens=500), timeout=25
        )
        r = r.strip().strip('"')
        if r and len(r) > 3 and not r.startswith("{"):
            return r
    except Exception:
        logger.debug("Enriquecimento do prompt de vídeo falhou — uso o texto original")
    return texto


# --- /video, 2.º motor (grátis): CogVideoX-5B oficial (Zhipu, ZeroGPU) — T2V verdadeiro ---

COGVIDEO_SPACE = "zai-org/CogVideoX-5B-Space"


def _run_cogvideo(prompt: str) -> str:
    """Bloqueante — texto→vídeo com o CogVideoX-5B oficial (open source, Space ZeroGPU),
    com rotação de tokens HF. Devolve o caminho local do MP4 ou levanta exceção."""
    from gradio_client import Client
    ultimo_erro: Exception | None = None
    for tok in _hf_tokens():
        if not _hf_alive(tok):
            continue
        try:
            c = Client(COGVIDEO_SPACE, token=tok, verbose=False,
                       httpx_kwargs={"timeout": 400})
            r = c.predict(
                prompt=(prompt or "cinematic scene, smooth motion")[:900],
                image_input=None,          # None → texto→vídeo verdadeiro
                video_input=None,
                video_strength=1.0,
                seed_value=random.randint(1, 999999),
                scale_status=False,        # upscale SD gasta quota extra
                rife_status=True,          # interpolação → movimento suave
                api_name="/generate",
            )
            vid = r[0].get("video") if isinstance(r, (tuple, list)) and isinstance(r[0], dict) else None
            if not vid or not os.path.exists(str(vid)):
                raise RuntimeError("CogVideoX não devolveu vídeo")
            return str(vid)
        except Exception as exc:
            if "quota" in str(exc).lower() or "gpu duration" in str(exc).lower():
                _hf_mark_dead(tok)
                ultimo_erro = exc
                continue
            raise
    if ultimo_erro:
        raise ultimo_erro
    raise RuntimeError("Sem quota ZeroGPU disponível hoje (todas as contas HF esgotadas)")


def _video_quota_msg(exc: Exception) -> str | None:
    """Detecta erro de quota ZeroGPU para mensagem amigável."""
    s = str(exc)
    if "ZeroGPU quota" in s or "GPU duration" in s or "quota" in s.lower():
        m = re.search(r"Try again in ([\dh :]+)", s)
        quando = m.group(1).strip() if m else "~21 horas"
        return f"⏳ A quota gratuita de GPU esgotou-se por agora. Repõe-se em {quando} — tenta depois!"
    return None


async def cmd_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Gera vídeo: texto→vídeo ou imagem→vídeo (responder a uma imagem)."""
    user = update.effective_user
    args = list(context.args or [])
    reply_img = None
    if update.message and update.message.reply_to_message and update.message.reply_to_message.photo:
        try:
            f = await update.message.reply_to_message.photo[-1].get_file()
            p = tempfile.mkstemp(suffix=".jpg")[1]
            await f.download_to_drive(p)
            reply_img = p
        except Exception:
            logger.exception("Falha ao obter imagem respondida")
    sub = (args[0].lower() if args else "")
    texto = " ".join(args[1:]) if sub in ("texto", "t") and len(args) > 1 else " ".join(args)

    # --- texto→vídeo / imagem→vídeo (LTX) ---
    if not texto:
        await update.message.reply_text(
            "Como usar:\n"
            "· `/video <descrição>` — gera vídeo a partir de texto\n"
            "· Responde a uma imagem com `/video faz-la mover-se` — anima a imagem\n"
            "· `/video <descrição>` com um URL de imagem — anima essa imagem"
        )
        return
    if user and _rate_limited(user.id):
        await update.message.reply_text("⏳ Muitos pedidos seguidos! Espera um pouco.")
        return
    thinking = await update.message.reply_text(
        "🎬 A gerar o vídeo (1–3 min, a IA está a renderizar)..." if not reply_img
        else "🎬 A animar a imagem (1–3 min)..."
    )
    img_for_ltx = reply_img
    if not img_for_ltx and re.match(r"^https?://\S+\.(jpe?g|png|webp)(\?|$)", texto, re.I):
        try:
            resp = await _http_get(texto, timeout=60)
            fd, img_for_ltx = tempfile.mkstemp(suffix=".jpg")
            with os.fdopen(fd, "wb") as fh:
                fh.write(resp.content)
            texto = "A cena da imagem ganha vida com movimento suave"
        except Exception:
            logger.exception("Falha ao baixar imagem-URL em /video")
    # Prompts noutras línguas seguem mal nos modelos de vídeo — traduzir/enriquecer p/ inglês
    prompt_en = await _video_prompt_en(texto)

    # ── 1.º motor: HF Inference Providers (Wan2.2) — créditos HF, sem fila ZeroGPU ──
    hf_payload = None
    if img_for_ltx:
        hf_payload = await _hf_i2v(img_for_ltx, prompt_en)
    else:
        hf_payload = await _hf_t2v(prompt_en)
    if hf_payload:
        cap = (
            f"🎬 {html.escape(texto[:120])}\n"
            f"🤖 {'Wan2.2 I2V-A14B' if img_for_ltx else 'Wan2.2 5B T2V'} · open source (HF)"
        )
        try:
            await update.message.reply_video(video=hf_payload, caption=cap, parse_mode=ParseMode.HTML)
            await thinking.delete()
        except Exception:
            logger.exception("Falha ao enviar vídeo HF")
            await thinking.edit_text("❌ O vídeo foi gerado mas o envio falhou. Tenta outra vez.")
        finally:
            if img_for_ltx and img_for_ltx != reply_img:
                try:
                    os.remove(img_for_ltx)
                except OSError:
                    pass
        return

    # ── 2.º motor: CogVideoX-5B (Space ZeroGPU grátis) — T2V verdadeiro, aderente ao prompt ──
    if not img_for_ltx:
        try:
            await thinking.edit_text("🎬 A gerar o vídeo com o CogVideoX-5B (open source)... 2-4 min")
            cog_path = await asyncio.to_thread(_run_cogvideo, prompt_en)
            try:
                await update.message.reply_video(
                    video=open(cog_path, "rb"),
                    caption=f"🎬 {html.escape(texto[:120])}\n🤖 CogVideoX-5B · open source",
                    parse_mode=ParseMode.HTML,
                )
                await thinking.delete()
            except Exception:
                logger.exception("Falha ao enviar vídeo CogVideoX")
                await thinking.edit_text("❌ O vídeo foi gerado mas o envio falhou. Tenta outra vez.")
            finally:
                try:
                    os.remove(cog_path)
                except OSError:
                    pass
            return
        except Exception as exc:
            logger.exception("CogVideoX falhou em /video — tento o LTX")
            if _video_quota_msg(exc):
                await thinking.edit_text("⏳ Quota ZeroGPU esgotada — a tentar motor alternativo...")

    # ── 3.º motor: LTX-Video destilado (Space ZeroGPU grátis) — T2V direto, sem imagem ──
    if not img_for_ltx:
        try:
            await thinking.edit_text("🎬 A gerar o vídeo com o LTX-Video (open source)... 1-2 min")
            loop = asyncio.get_running_loop()
            res_ltx = await loop.run_in_executor(None, _run_ltx, prompt_en, None, 3.0, 512.0, 704.0)
            if res_ltx:
                payload, url = res_ltx
                try:
                    await update.message.reply_video(
                        video=payload,
                        caption=f"🎬 {html.escape(texto[:120])}\n🤖 LTX-Video · open source",
                        parse_mode=ParseMode.HTML,
                    )
                    await thinking.delete()
                except Exception:
                    logger.exception("Falha ao enviar vídeo LTX")
                    await thinking.edit_text(f"🎬 O vídeo foi gerado mas o envio falhou. Vê aqui:\n{url}")
                return
        except Exception as exc:
            logger.exception("LTX T2V falhou em /video — tento o Wan")
            if _video_quota_msg(exc):
                await thinking.edit_text("⏳ Quota ZeroGPU esgotada — a tentar motor alternativo...")

    # ── Fonte principal: Wan2.2 Lightning (open source) — gera a imagem inicial e anima ──
    wan_path = None
    try:
        if not img_for_ltx:
            try:
                u = (
                    "https://image.pollinations.ai/prompt/" + urllib.parse.quote(prompt_en[:300])
                    + f"?width=768&height=768&nologo=true&model=z-image&seed={random.randint(1, 999999)}"
                )
                resp = await _http_get(u, timeout=120)
                fd, img_for_ltx = tempfile.mkstemp(suffix=".jpg")
                with os.fdopen(fd, "wb") as fh:
                    fh.write(resp.content)
            except Exception:
                logger.exception("Falha ao gerar imagem inicial para o Wan")
        if img_for_ltx:
            try:
                await thinking.edit_text("🎬 A animar com o Wan2.2 (open source)... 1-2 minutos")
            except Exception:
                pass
            wan_path = await asyncio.to_thread(_run_wan, img_for_ltx, prompt_en)
    except Exception:
        logger.exception("Wan falhou em /video — tento o LTX")
        wan_path = None
    if wan_path:
        try:
            await update.message.reply_video(
                video=open(wan_path, "rb"),
                caption=f"🎬 {html.escape(texto[:120])}\n🤖 Wan2.2 I2V · open source",
                parse_mode=ParseMode.HTML,
            )
            await thinking.delete()
        except Exception:
            logger.exception("Falha ao enviar vídeo Wan")
            await thinking.edit_text("❌ O vídeo foi gerado mas o envio falhou. Tenta outra vez.")
        finally:
            try:
                os.remove(wan_path)
            except OSError:
                pass
        return

    # ── Fonte secundária: Veo (Google — o motor por trás do flow.google) ──
    if _GEMINI_KEY and _gemini_disponivel("veo") and not img_for_ltx:
        try:
            await thinking.edit_text(
                "🎬 A gerar o vídeo com o Veo da Google (motor do Flow)... "
                "pode demorar 2-6 minutos"
            )
            payload_veo = await asyncio.to_thread(_gemini_poll_video, prompt_en)
            cap_v = f"🎬 {html.escape(texto[:120])}\n🤖 Veo · Google Flow"
            try:
                await update.message.reply_video(video=payload_veo, caption=cap_v, parse_mode=ParseMode.HTML)
                await thinking.delete()
            except Exception:
                logger.exception("Falha ao enviar vídeo Veo")
                await thinking.edit_text("🎬 O vídeo foi gerado mas o envio falhou. Tenta outra vez.")
            return
        except Exception:
            logger.exception("Veo falhou em /video — uso o LTX")
            try:
                await thinking.edit_text(
                    "🔄 O Veo da Google não respondeu — a gerar pelo motor alternativo (LTX-Video)..."
                )
            except Exception:
                pass
    loop = asyncio.get_running_loop()
    try:
        res = await loop.run_in_executor(None, _run_ltx, texto, img_for_ltx, 3.0, 512.0, 704.0)
    except Exception as exc:
        logger.exception("LTX falhou em /video")
        if _video_quota_msg(exc):
            # Fallback sem GPU: Ken Burns (zoom cinematográfico) sobre uma imagem
            await thinking.edit_text(
                "⏳ GPU gratuita esgotada — a gerar vídeo alternativo na CPU "
                "(imagem gerada por IA + movimento de câmara)...")
            kb_img = img_for_ltx
            kb_tmp = None
            if not kb_img:
                try:
                    u = (
                        "https://image.pollinations.ai/prompt/" + urllib.parse.quote(prompt_en[:300])
                        + f"?width=1024&height=1024&nologo=true&model=z-image&seed={random.randint(1, 999999)}"
                    )
                    resp = await _http_get(u, timeout=120)
                    fd, kb_tmp = tempfile.mkstemp(suffix=".jpg")
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(resp.content)
                    kb_img = kb_tmp
                except Exception:
                    logger.exception("Falha ao gerar imagem p/ Ken Burns")
            if kb_img:
                kb = os.path.join(tempfile.gettempdir(), f"neobot_kb_{random.randint(1,999999)}.mp4")
                if _kenburns_video(kb_img, kb, 8):
                    try:
                        await update.message.reply_video(
                            video=open(kb, "rb"),
                            caption=(
                                f"🎬 {html.escape(texto[:120])}\n"
                                "🤖 Modo CPU: imagem IA + movimento de câmara (Ken Burns). "
                                "O vídeo gerado por difusão volta quando a GPU gratuita repor."
                            ),
                            parse_mode=ParseMode.HTML,
                        )
                        await thinking.delete()
                    except Exception:
                        logger.exception("Falha ao enviar Ken Burns")
                        await thinking.edit_text("❌ O vídeo alternativo foi gerado mas o envio falhou.")
                    finally:
                        try:
                            os.remove(kb)
                        except OSError:
                            pass
                    return
            await thinking.edit_text(
                "⏳ A quota de GPU esgotou-se e o modo alternativo também falhou. Tenta mais tarde "
                "(repõe em ~8h) — ou usa /image entretanto."
            )
            return
        await thinking.edit_text("❌ A geração de vídeo falhou agora. Tenta outra vez em instantes.")
        return
    finally:
        if img_for_ltx and img_for_ltx != reply_img:
            try:
                os.remove(img_for_ltx)
            except OSError:
                pass
    if not res:
        await thinking.edit_text("❌ A geração de vídeo falhou agora. Tenta outra vez em instantes.")
        return
    payload, url = res
    modo = "🎞 Imagem → Vídeo" if img_for_ltx else "✍️ Texto → Vídeo"
    caption = f"{modo} · LTX-Video\n💬 {html.escape(texto[:150])}"
    try:
        await update.message.reply_video(video=payload, caption=caption, parse_mode=ParseMode.HTML)
        await thinking.delete()
    except Exception:
        logger.exception("Falha ao enviar vídeo")
        await thinking.edit_text(f"🎬 O vídeo foi gerado mas excede o limite do Telegram. Vê aqui:\n{url}")


# --- /radio ---

RADIO_ESTACOES = [
    # (nome, stream_url)
    ("Rádio Comercial", "https://stream-icy.bauermedia.pt/comercial.mp3"),
    ("TSF Rádio Notícias", "https://directo.tsf.pt/tsfdirecto.mp3"),
    ("RFM", "https://23603.live.streamtheworld.com/RFMAAC.aac"),
    ("Cidade FM", "https://stream-icy.bauermedia.pt/cidade.mp3"),
    ("M80 Rádio", "https://stream-icy.bauermedia.pt/m80.mp3"),
    ("Smooth FM", "https://stream-icy.bauermedia.pt/smooth.aac"),
    ("Antena 1 (RTP)", "http://streaming-live-app.rtp.pt/liveradio/antena180a/playlist.m3u8"),
    ("Rádio Observador", "http://195.23.85.126:8455/listen.pls?sid=1"),
    ("Radar", "http://proic1.redeaudio.com/radar_aac"),
    ("Rádio Amália (Fado)", "http://centova.radio.com.pt:9496/;"),
]


async def cmd_radio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    linhas = [
        "📻 <b>Rádios Portuguesas</b> — toca no navegador:",
        "",
        "🌟 <b>Em destaque — Rádio parceira HellGate:</b>",
        "🎛 <a href=\"https://hellgate-radio.duckdns.org/radio\">HellGate Radio — OUVIR</a>",
        "🌐 Página da rádio: https://hellgate-radio.duckdns.org",
        "",
        "🎧 <b>Outras rádios:</b>",
    ]
    for nome, url in RADIO_ESTACOES:
        linhas.append(f"▸ {html.escape(nome)} — {url}")
    linhas += [
        "",
        "💡 Toca num link para abrir o stream (funciona no VLC, browser, etc.).",
    ]
    await update.message.reply_text("\n".join(linhas), parse_mode=ParseMode.HTML, disable_web_page_preview=True)


# --- /streamhub (hub de sites de streaming: filmes, séries e canais IPTV) ---

STREAMHUB_HUBS = [
    ("FMHY — a maior lista de streaming", "https://fmhy.net/video"),
    ("ClipBox", "https://clipbox.mov/"),
    ("RBTV", "https://rbtv.pro/"),
    ("NetFly", "https://netflyapp.com/pt"),
    ("Lokke (huhu.to)", "https://lokke.app/download"),
    ("Cyfer — app de streaming (releases)", "https://github.com/FortunasXP/Cyfer-Streaming-Releases/releases"),
]

STREAMHUB_FILMES = [
    ("OnlyFlix", "https://onlyflix.to/"),
    ("MegaTuga", "https://www.megatuga.site/"),
    ("StreamGoblin", "https://streamgoblin.com/"),
    ("Cinegram", "https://cinegram.tv/home/"),
    ("WarezTuga", "https://wareztuga.io/"),
    ("Tugaflix", "https://tugaflix.site/"),
    ("TugaStream", "https://tugastream.top/"),
    ("Mirana TV", "https://mirana.tv/"),
    ("Cineby", "https://cineby.win/"),
    ("FMovies", "https://www.f-movies.org/"),
    ("Cineby WS", "https://cineby.ws/"),
    ("BrocoFlix", "https://livezy.click/brocoflix/"),
    ("BitCine", "https://bitcine.one/"),
    ("CineHD", "https://cinehd.vc/"),
    ("FilminCuk", "https://filmincuk.org/"),
    ("StreamIMDB", "https://streamimdb.ru/"),
    ("Encontrei", "https://encontrei.me/"),
    ("Overflix", "https://www.overflix.beauty/"),
    ("Vizer", "https://www.vizer.men"),
    ("PobreflixTV", "https://www.pobreflixtv.locker"),
    ("PixelFlix", "https://pixelflix.cc/"),
    ("TugaStreams", "https://tugastreams.st/"),
]

STREAMHUB_IPTV = [
    ("SportsOnline — programação (vc)", "https://sportsonline.vc/prog.txt"),
    ("SportsOnline — programação (pk)", "https://sportsonline.pk/prog.txt"),
    ("SportsOnline — programação (cx)", "https://sportsonline.cx/prog.txt"),
    ("RBTV77", "https://rbtv77.com.co/"),
    ("IPTV Web", "https://iptv-web.app/#PH"),
    ("Worlds TV Mobile — desporto", "https://worldstvmobile.com/category/sports"),
    ("FCTV33", "https://fctv33.vip/download/"),
    ("Canais TV (HF Space) ⭐", "https://huggingface.co/spaces/ptlegion/canais-tv"),
    ("NEO IPTV ⭐", "https://ptlegion.itch.io/neo-iptv"),
    ("NeoStreams", "https://neostreams.pages.dev/"),
]

STREAMHUB_BTV = [
    ("BTV ao vivo", "https://sportzonline.click/channels/pt/btv.php"),
]

# Fonte da lista (pastebin mantido pelo fr33w0rld) — usada nas atualizações
STREAMHUB_FONTE = "https://pastebin.com/W78Lk6nb"


def _streamhub_sec(titulo: str, sites: list[tuple[str, str]]) -> list[str]:
    linhas = [f"", f"<b>{titulo}</b>"]
    for nome, url in sites:
        # Nome como hiperligação — o URL fica oculto (sem preview de link)
        linhas.append(f"▸ <a href=\"{url}\">{html.escape(nome)}</a>")
    return linhas


async def cmd_streamhub(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Lista de referência de sites de streaming (filmes, séries, IPTV)."""
    cat = " ".join(context.args).strip().lower() if context.args else ""
    texto = "🌐 <b>NEOBOT StreamHub</b> — Sites de Streaming Top List 2026\n"
    if cat in ("", "tudo", "all"):
        texto += "".join(
            _streamhub_sec("🌟 Hubs / Top list", STREAMHUB_HUBS)
            + _streamhub_sec("🎬 Filmes & Séries", STREAMHUB_FILMES)
            + _streamhub_sec("📡 IPTV — Canais & Desporto", STREAMHUB_IPTV)
            + _streamhub_sec("📺 BTV", STREAMHUB_BTV)
        )
    elif cat.startswith("filme") or cat.startswith("serie") or cat == "séries":
        texto += "".join(
            _streamhub_sec("🌟 Hubs / Top list", STREAMHUB_HUBS)
            + _streamhub_sec("🎬 Filmes & Séries", STREAMHUB_FILMES)
        )
    elif "iptv" in cat or "canal" in cat:
        texto += "".join(_streamhub_sec("📡 IPTV — Canais & Desporto", STREAMHUB_IPTV))
    elif "btv" in cat:
        texto += "".join(_streamhub_sec("📺 BTV", STREAMHUB_BTV))
    else:
        texto += (
            "\nCategoria não reconhecida. Usa:\n"
            "· <code>/streamhub</code> — lista completa\n"
            "· <code>/streamhub filmes</code> — sites de filmes e séries\n"
            "· <code>/streamhub iptv</code> — canais IPTV\n"
            "· <code>/streamhub btv</code> — canal BTV"
        )
    texto += f"\n🔗 Fonte/updates: {STREAMHUB_FONTE}\n\n📡 Free Knowledge is the most Powerful Weapon 💻"
    await update.message.reply_text(texto, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


# --- /capcut (alternativas opensource ao CapCut) ---

CAPCUT_OSS = [
    ("Shotcut ⭐ — editor completo, sem marca de água", "https://shotcut.org/download/"),
    ("Kdenlive — profissional, efeitos avançados", "https://kdenlive.org/download/"),
    ("OpenShot — simples e leve, ideal para começar", "https://www.openshot.org/download/"),
    ("Olive — editor não-linear moderno", "https://olivevideoeditor.org/download.php"),
    ("Blender VSE — suíte 3D com editor de vídeo", "https://www.blender.org/download/"),
    ("Avidemux — cortes e conversões rápidas", "https://avidemux.sourceforge.net/download.html"),
    ("CapWeb — clone web do CapCut (abre no browser)", "https://imgly.github.io/capcut-clone/"),
]

CAPCUT_WEB = [
    ("Canva Video — templates + IA", "https://www.canva.com/features/video-editor/"),
    ("InVideo — criação com IA", "https://invideo.io/"),
    ("Animoto — vídeos profissionais rápidos", "https://animoto.com/online-video-maker"),
    ("Magisto — edição inteligente automática", "https://www.magisto.com/"),
    ("Desygner — editor gratuito online", "https://www.desygner.com/"),
]


# --- /kodi: media center + repositório e player NEO IPTV ---

KODI_DOWNLOAD = "https://kodi.tv/download/"
KODI_REPO = "https://neoiptv.surge.sh"
NEO_IPTV = "https://ptlegion.itch.io/neo-iptv"


async def cmd_kodi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Info do Kodi: download oficial, repositório NEO IPTV e player NEO IPTV."""
    texto = (
        "🎬 <b>KODI — Media Center</b>\n\n"
        f"⬇️ <b>Download oficial</b> (Windows/Mac/Linux/Android/Raspberry):\n"
        f"<a href=\"{KODI_DOWNLOAD}\">kodi.tv/download</a>\n\n"
        f"📦 <b>Repositório NEO IPTV</b> (instala add-ons dentro do Kodi):\n"
        f"<a href=\"{KODI_REPO}\">neoiptv.surge.sh</a>\n\n"
        f"📺 <b>NEO IPTV Player</b> (Android):\n"
        f"<a href=\"{NEO_IPTV}\">ptlegion.itch.io/neo-iptv</a>\n\n"
        "💡 Instala o Kodi → adiciona a fonte do repositório → instala os add-ons "
        "→ abre listas IPTV com /iptv ou canais com /canal."
    )
    await update.message.reply_text(texto, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def cmd_capcut(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Alternativas opensource e web ao CapCut, com downloads diretos."""
    cat = " ".join(context.args).strip().lower() if context.args else ""
    texto = "🎬 <b>NEOBOT CapCut Alternatives</b> — Substitui o CapCut grátis\n"
    if cat in ("", "tudo", "all"):
        texto += "".join(
            _streamhub_sec("💻 OpenSource — instala no PC (Windows/Mac/Linux)", CAPCUT_OSS)
            + _streamhub_sec("🌐 Web / IA — direto no browser", CAPCUT_WEB)
        )
    elif cat.startswith("pc") or cat.startswith("desk") or "open" in cat or "os" == cat:
        texto += "".join(_streamhub_sec("💻 OpenSource — downloads diretos", CAPCUT_OSS))
    elif "ia" in cat or "web" in cat or "online" in cat:
        texto += "".join(_streamhub_sec("🌐 Web / IA — direto no browser", CAPCUT_WEB))
    else:
        texto += (
            "\nCategoria não reconhecida. Usa:\n"
            "· <code>/capcut</code> — lista completa\n"
            "· <code>/capcut pc</code> — apps opensource para instalar\n"
            "· <code>/capcut ia</code> — editores web/IA no browser"
        )
    texto += "\n\n✅ Todas as opções opensource são 100% gratuitas e sem marca de água."
    await update.message.reply_text(texto, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


# --- /iptv e /canal (fontes por página web: Rebel + SportOnline + TV Garden) ---

try:  # corre como script (py bot.py) ou como módulo
    from iptv import PlaylistVazia, get_playlist
except ImportError:  # pragma: no cover
    from neobot.iptv import PlaylistVazia, get_playlist

_IPTV_LIMITE_LISTA = 15


async def cmd_iptv(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Estado da playlist + categorias (/iptv, /iptv <filtro>, /iptv validar <cat>)."""
    pl = get_playlist()
    args = " ".join(context.args).strip()
    try:
        if args.lower().startswith("validar"):
            termo = args[len("validar"):].strip()
            if not termo:
                await update.message.reply_text(
                    "Usa: `/iptv validar <categoria>` — ex: `/iptv validar portuguese`",
                    parse_mode="Markdown",
                )
                return
            msg = await update.message.reply_text(f"⏳ A validar canais de “{termo}”…")
            grupos = await pl.grupos()
            alvo = next((g for g, _ in grupos if termo.lower() in g.lower()), None)
            if not alvo:
                await msg.edit_text(f"Categoria não encontrada: {html.escape(termo)}")
                return
            res = await pl.validar_grupo(alvo, limite=20)
            ok = sum(1 for _, vivo in res if vivo)
            linhas = [f"📡 <b>{html.escape(alvo)}</b> — {ok}/{len(res)} ativos\n"]
            for c, vivo in res:
                linhas.append(f"{'✅' if vivo else '❌'} {html.escape(c.nome)}")
            await msg.edit_text("\n".join(linhas), parse_mode=ParseMode.HTML)
            return

        if args:
            filtro = args.lower()
            grupos = [(g, n) for g, n in await pl.grupos() if filtro in g.lower()][:25]
        else:
            grupos = sorted(await pl.grupos(), key=lambda x: -x[1])[:25]
        est = await pl.estado()
        texto = (
            "📺 <b>NEOBOT IPTV</b> — por página web (mundial)\n"
            f"Canais: <b>{est['canais']}</b> "
            f"<i>(Rebel: {est['canais'] - est.get('szo', 0) - est.get('garden', 0)} · "
            f"SportOnline: {est.get('szo', 0)} · TV Garden: {est.get('garden', 0)})</i> · "
            f"Categorias: <b>{est['grupos']}</b>\n"
            f"Streams diretos: <b>{est['streams']}</b> · Páginas web: <b>{est['web']}</b>\n\n"
        )
        if not grupos:
            texto += "Nenhuma categoria encontrada.\nUsa <code>/iptv</code> para ver as principais."
        else:
            for g, n in grupos:
                texto += f"▸ {html.escape(g)} <i>({n})</i>\n"
            texto += "\nCanais: <code>/canal &lt;categoria ou nome&gt;</code> (ex: <code>/canal sport tv</code>)"
        await update.message.reply_text(
            texto, parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )
    except PlaylistVazia as e:
        await update.message.reply_text(f"⚠️ {e}")
    except Exception as e:
        logger.error("Erro no /iptv", exc_info=True)
        await update.message.reply_text(
            f"⚠️ Erro inesperado no /iptv: {html.escape(str(e)) or 'desconhecido'}\n"
            "Tenta outra vez dentro de minutos."
        )


async def cmd_canal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Procura canais por nome/categoria; /canal <n> apanha um resultado anterior."""
    pl = get_playlist()
    termo = " ".join(context.args).strip()
    if not termo:
        await update.message.reply_text(
            "Usa: `/canal <nome>` — ex: `/canal sport tv` — ou `/canal <n>` para apanhar "
            "um resultado da última procura",
            parse_mode="Markdown",
        )
        return

    ultimos = context.chat_data.get("iptv_last") or []
    if termo.isdigit() and ultimos:
        i = int(termo) - 1
        if 0 <= i < len(ultimos):
            c = ultimos[i]
            if c.web:
                await update.message.reply_text(
                    f"🌐 <b>{html.escape(c.nome)}</b>\nCategoria: {html.escape(c.grupo or '—')}\n\n"
                    f"Este canal não tem stream direto — abre como página:\n"
                    f"<a href=\"{html.escape(c.web, quote=True)}\">{html.escape(c.web)}</a>",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                return
            if c.url:
                # Stream direto (lista Rebel: .m3u8/.mpd) — funciona como está
                await update.message.reply_text(
                    f"📺 <b>{html.escape(c.nome)}</b>\nCategoria: {html.escape(c.grupo or '—')}\n\n"
                    f"▶️ <a href=\"{html.escape(c.url, quote=True)}\">Abrir stream direto</a>\n"
                    f"<code>{html.escape(c.url, quote=True)}</code>",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            else:
                await update.message.reply_text(
                    "❌ Entrada sem stream nem página web — tenta outro resultado.",
                )
        else:
            await update.message.reply_text(f"Só há {len(ultimos)} resultados — usa 1 a {len(ultimos)}.")
        return

    try:
        res = await pl.procurar(termo, limite=_IPTV_LIMITE_LISTA)
        nota = ""
        if not res:
            grupos = [g for g, _ in await pl.grupos() if termo.lower() in g.lower()]
            if grupos:
                nota = f"Categoria: <b>{html.escape(grupos[0])}</b>\n\n"
                res = await pl.do_grupo(grupos[0], limite=_IPTV_LIMITE_LISTA)
        if not res:
            await update.message.reply_text(f"Sem resultados para “{html.escape(termo)}”.")
            return
        context.chat_data["iptv_last"] = res
        linhas = [f"🔎 <b>Resultados para “{html.escape(termo)}”</b>\n{nota}"]
        for i, c in enumerate(res, 1):
            if c.url:
                pag = f' · <a href="{html.escape(c.web, quote=True)}">🌐 página</a>' if c.web else ""
                linhas.append(
                    f"{i}. {html.escape(c.nome)} → "
                    f"<a href=\"{html.escape(c.url, quote=True)}\">stream</a>{pag}"
                )
            elif c.web:
                linhas.append(
                    f"{i}. {html.escape(c.nome)} → "
                    f"<a href=\"{html.escape(c.web, quote=True)}\">🌐 página web</a>"
                )
            else:
                linhas.append(f"{i}. {html.escape(c.nome)}")
        linhas.append(
            "\nUsa <code>/canal &lt;n&gt;</code> para ver um resultado da lista."
        )
        await update.message.reply_text(
            "\n".join(linhas), parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )
    except PlaylistVazia as e:
        await update.message.reply_text(f"⚠️ {e}")
    except Exception as e:
        logger.error("Erro no /canal", exc_info=True)
        await update.message.reply_text(
            f"⚠️ Erro inesperado no /canal: {html.escape(str(e)) or 'desconhecido'}\n"
            "Tenta outra vez dentro de minutos."
        )


# --- /phone ---

async def cmd_phone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    numero = " ".join(context.args).strip()
    if not numero:
        await update.message.reply_text("Como usar:\n`/phone +351912345678`", parse_mode="Markdown")
        return
    if phonenumbers is None:
        await update.message.reply_text("❌ O módulo `phonenumbers` não está instalado neste servidor.")
        return
    try:
        parsed = phonenumbers.parse(numero, None)
    except phonenumbers.NumberParseException as exc:
        await update.message.reply_text(f"❌ Número inválido: {exc}")
        return
    if not phonenumbers.is_valid_number(parsed):
        await update.message.reply_text("❌ Este número não parece ser válido.")
        return
    regiao = _pn_geocoder.description_for_number(parsed, "pt") or "?"
    operadora = _pn_carrier.name_for_number(parsed, "pt") or "?"
    fusos = ", ".join(_pn_timezone.time_zones_for_number(parsed)) or "?"
    tipo = phonenumbers.number_type(parsed)
    tipos = {
        phonenumbers.PhoneNumberType.MOBILE: "📱 Móvel",
        phonenumbers.PhoneNumberType.FIXED_LINE: "☎️ Fixo",
        phonenumbers.PhoneNumberType.FIXED_LINE_OR_MOBILE: "☎️/📱 Fixo ou móvel",
        phonenumbers.PhoneNumberType.VOIP: "💻 VoIP",
        phonenumbers.PhoneNumberType.TOLL_FREE: "🆓 Gratuito",
    }
    texto = (
        f"📞 *{phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.INTERNATIONAL)}*\n"
        f"🌍 País: +{parsed.country_code} ({regiao})\n"
        f"🏷️ Tipo: {tipos.get(tipo, 'Outro')}\n"
        f"📡 Operadora: {operadora}\n"
        f"🕓 Fuso: {fusos}"
    )
    try:
        await update.message.reply_text(texto, parse_mode=ParseMode.HTML)
    except Exception:
        await update.message.reply_text(texto)


# --- Health server (obrigatório em hospedagem: HF Spaces/Koyeb fazem probe HTTP;
#     sem porta aberta o container é considerado morto) ---
_health_started = False


def _start_health_server() -> None:
    """HTTP mínimo na porta $PORT (8080 por defeito): / e /healthz → 200 OK."""
    global _health_started
    if _health_started:
        return
    _health_started = True
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Health(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("NEOBOT online 🤖".encode())

        def log_message(self, *args: object) -> None:  # silencia access log
            pass

    port = int(os.environ.get("PORT", "7860"))
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", port), _Health)
    except OSError as exc:
        logger.warning("Health server não arrancou na porta %s: %s", port, exc)
        return
    threading.Thread(target=srv.serve_forever, daemon=True, name="health-server").start()
    logger.info("Health server a escutar na porta %s", port)


async def _keepalive_loop(app: Application) -> None:
    """Mantém o serviço acordado: ping à URL pública (cloud) ou local.

    Na cloud (Render/Koyeb), instâncias grátis adormecem sem tráfego — o
    self-ping à URL pública conta como tráfego e mantém o bot 24/7.
    """
    public = _public_url().rstrip("/")
    port = os.environ.get("PORT", "7860")
    url = f"{public}/healthz" if public else f"http://127.0.0.1:{port}/healthz"
    await asyncio.sleep(60)
    while True:
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                r = await client.get(url)
                logger.info("Keepalive self-ping: %s", r.status_code)
        except Exception as exc:  # não deve nunca derrubar o bot
            logger.warning("Keepalive falhou (inofensivo): %s", exc)
        await asyncio.sleep(300)


def _public_url() -> str:
    """URL pública do serviço na cloud, se existir (Render ou Koyeb)."""
    u = (os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("KOYEB_PUBLIC_DOMAIN") or "").strip()
    if u and not u.startswith("http"):
        u = f"https://{u}"
    return u.rstrip("/")


# ============================================================
# 📊 /stats — participação e estatísticas
#
# O runner do GitHub Actions é efémero (checkout novo a cada turno de 6h), pelo
# que um ficheiro local desapareceria ao fim de cada turno. O estado vive em
# memória e é gravado em data/participation.json via API de conteúdos do GitHub
# (GITHUB_TOKEN + contents: write), o que o faz sobreviver aos turnos. Sem
# GITHUB_REPOSITORY/token — por exemplo a correr em casa — usa o ficheiro local.
# ============================================================

_STATS_PATH = "data/participation.json"
_STATS_REFRESH = 900  # segundos entre gravações (entre elas, o estado está em memória)
_STATS_PERIOD_DAYS = 30  # duração do período antes do reset automático

_stats_state: dict | None = None
_stats_sha: str | None = None
_stats_dirty = False
_stats_branch_ok = False
_stats_lock = asyncio.Lock()


def _stats_local_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), _STATS_PATH)


def _stats_token() -> str:
    return (os.environ.get("NEOBOT_STATE_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()


def _stats_repo_enabled() -> bool:
    return bool(os.environ.get("GITHUB_REPOSITORY", "").strip() and _stats_token())


def _stats_branch() -> str:
    """Ramo onde vive o estado — fora do main, para o bot nunca mexer no código."""
    return (os.environ.get("NEOBOT_STATE_BRANCH") or "stats").strip() or "stats"


def _stats_base_branch() -> str:
    """Ramo de onde o ramo de estado é criado quando ainda não existe."""
    return (os.environ.get("NEOBOT_STATE_BRANCH_FROM") or "main").strip() or "main"


def _stats_url() -> str:
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    return f"https://api.github.com/repos/{repo}/contents/{_STATS_PATH}"


def _stats_headers() -> dict:
    return {
        "Authorization": f"Bearer {_stats_token()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _stats_empty() -> dict:
    return {"last_reset": datetime.now().strftime("%Y-%m-%d"), "users": {}}


def _stats_zero(data: dict) -> None:
    """Zera os contadores e abre um novo período (mantém as identidades)."""
    for info in (data.get("users") or {}).values():
        info["message_count"] = 0
        info["command_counts"] = {}
    data["last_reset"] = datetime.now().strftime("%Y-%m-%d")


def _stats_normalize_and_sync(data: object) -> dict:
    """Normaliza e, se o reset do período disparou, marca o estado para gravar."""
    global _stats_dirty
    antes = data.get("last_reset") if isinstance(data, dict) else None
    data = _stats_normalize(data)
    if data.get("last_reset") != antes:
        _stats_dirty = True
    return data


def _stats_normalize(data: object) -> dict:
    """Garante a estrutura mínima e aplica o reset automático do período."""
    if not isinstance(data, dict):
        return _stats_empty()
    data.setdefault("last_reset", datetime.now().strftime("%Y-%m-%d"))
    if not isinstance(data.get("users"), dict):
        data["users"] = {}
    try:
        inicio = datetime.strptime(str(data["last_reset"]), "%Y-%m-%d")
    except ValueError:
        data["last_reset"] = datetime.now().strftime("%Y-%m-%d")
        return data
    if datetime.now() - inicio >= timedelta(days=_STATS_PERIOD_DAYS):
        _stats_zero(data)
    return data


async def _stats_load() -> dict:
    """Repositório → ficheiro local → estado vazio."""
    global _stats_sha
    if _stats_repo_enabled():
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.get(
                    _stats_url(), headers=_stats_headers(), params={"ref": _stats_branch()}
                )
            if resp.status_code == 200:
                corpo = resp.json()
                _stats_sha = corpo.get("sha")
                bruto = base64.b64decode(corpo.get("content") or "").decode("utf-8")
                return _stats_normalize_and_sync(json.loads(bruto))
            if resp.status_code == 404:
                _stats_sha = None
                logger.info("/stats: sem estado no repositório, a começar do zero")
                return _stats_empty()
            logger.warning("/stats: GitHub respondeu %s ao ler e não há ficheiro local a usar", resp.status_code)
            return _stats_empty()
        except Exception:
            logger.warning("/stats: falha a ler o estado remoto", exc_info=True)
            return _stats_empty()
    try:
        with open(_stats_local_path(), encoding="utf-8") as fh:
            return _stats_normalize_and_sync(json.load(fh))
    except (OSError, json.JSONDecodeError):
        return _stats_empty()


async def _stats_ensure_branch() -> bool:
    """Garante que o ramo de estado existe (cria-o a partir do main, se preciso)."""
    global _stats_branch_ok
    ramo = _stats_branch()
    if _stats_branch_ok or ramo == _stats_base_branch():
        return True
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    api = f"https://api.github.com/repos/{repo}"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            existe = await client.get(f"{api}/git/ref/heads/{ramo}", headers=_stats_headers())
            if existe.status_code == 200:
                _stats_branch_ok = True
                return True
            if existe.status_code != 404:
                logger.warning("/stats: GitHub respondeu %s ao ver o ramo %s", existe.status_code, ramo)
                return False
            base = await client.get(f"{api}/git/ref/heads/{_stats_base_branch()}", headers=_stats_headers())
            if base.status_code != 200:
                logger.warning("/stats: não consegui ler o ramo %s", _stats_base_branch())
                return False
            sha = ((base.json() or {}).get("object") or {}).get("sha")
            if not sha:
                logger.warning("/stats: ramo %s sem sha", _stats_base_branch())
                return False
            criado = await client.post(
                f"{api}/git/refs",
                headers=_stats_headers(),
                json={"ref": f"refs/heads/{ramo}", "sha": sha},
            )
        if criado.status_code in (201, 422):  # 422 = já existe entretanto
            if criado.status_code == 201:
                logger.info("/stats: ramo %s criado a partir de %s", ramo, _stats_base_branch())
            _stats_branch_ok = True
            return True
        logger.warning("/stats: GitHub respondeu %s ao criar o ramo %s", criado.status_code, ramo)
        return False
    except Exception:
        logger.warning("/stats: falha a preparar o ramo %s", ramo, exc_info=True)
        return False


async def _stats_refresh_sha() -> None:
    """Relê o sha do ficheiro remoto (preciso depois de 409/422)."""
    global _stats_sha
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(
                _stats_url(), headers=_stats_headers(), params={"ref": _stats_branch()}
            )
        if resp.status_code == 200:
            _stats_sha = resp.json().get("sha")
        elif resp.status_code == 404:
            _stats_sha = None
    except Exception:
        logger.warning("/stats: falha a reler o sha do ficheiro", exc_info=True)


async def _stats_save(data: dict) -> None:
    """Grava no repositório (se configurado) e também no ficheiro local."""
    global _stats_sha
    conteudo = json.dumps(data, ensure_ascii=False, indent=2)
    if _stats_repo_enabled() and await _stats_ensure_branch():
        if _stats_sha is None:  # primeiro save no ramo: precisa do sha, se o ficheiro já lá estiver
            await _stats_refresh_sha()
        for tentativa in range(2):
            payload = {
                "message": "stats: atualiza participacao do NEOBOT",
                "content": base64.b64encode(conteudo.encode("utf-8")).decode("ascii"),
                "branch": _stats_branch(),
            }
            if _stats_sha:
                payload["sha"] = _stats_sha
            try:
                async with httpx.AsyncClient(timeout=20) as client:
                    resp = await client.put(_stats_url(), headers=_stats_headers(), json=payload)
            except Exception:
                logger.warning("/stats: falha a gravar no repositório", exc_info=True)
                break
            if resp.status_code in (200, 201):
                _stats_sha = (resp.json().get("content") or {}).get("sha") or _stats_sha
                logger.info("/stats: estado gravado no repositório")
                return
            if resp.status_code in (409, 422) and tentativa == 0:
                # sha em falta (422) ou desatualizado (409): relê e repete uma vez
                await _stats_refresh_sha()
                continue
            logger.warning("/stats: GitHub respondeu %s ao gravar", resp.status_code)
            break
    try:
        caminho = _stats_local_path()
        os.makedirs(os.path.dirname(caminho), exist_ok=True)
        with open(caminho, "w", encoding="utf-8") as fh:
            fh.write(conteudo)
    except OSError:
        logger.warning("/stats: falha a gravar o ficheiro local", exc_info=True)


async def _stats() -> dict:
    """Estado em memória, carregado uma única vez por processo."""
    global _stats_state
    async with _stats_lock:
        if _stats_state is None:
            _stats_state = await _stats_load()
            if _stats_repo_enabled():
                # Grava logo no arranque: cria o ramo se não existir e deixa no log
                # e no histórico do ramo a prova de que este runner consegue escrever.
                _stats_state = _stats_normalize_and_sync(_stats_state)
                _stats_state["last_boot"] = datetime.now().isoformat(timespec="seconds")
                await _stats_save(_stats_state)
        return _stats_state


async def _stats_flush_loop() -> None:
    """Persiste o estado periodicamente enquanto houver alterações."""
    global _stats_dirty
    while True:
        await asyncio.sleep(_STATS_REFRESH)
        if not _stats_dirty or _stats_state is None:
            continue
        _stats_dirty = False
        try:
            await _stats_save(_stats_state)
        except Exception:  # o rastreio nunca pode matar o bot
            logger.warning("/stats: falha ao persistir", exc_info=True)


async def rastrear_participacao(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Conta uma mensagem (e o comando, se for o caso) por utilizador."""
    global _stats_dirty
    msg = update.effective_message
    user = update.effective_user
    if msg is None or user is None or user.is_bot:
        return
    try:
        data = await _stats()
        user_id = str(user.id)
        info = data["users"].setdefault(
            user_id,
            {
                "username": "",
                "first_name": "Anónimo",
                "last_name": "",
                "message_count": 0,
                "command_counts": {},
                "last_seen": None,
            },
        )
        # Os nomes mudam; mantém sempre a versão mais recente.
        info["username"] = user.username or info.get("username") or ""
        info["first_name"] = user.first_name or info.get("first_name") or "Anónimo"
        info["last_name"] = user.last_name or ""
        info["message_count"] = int(info.get("message_count") or 0) + 1
        info["last_seen"] = datetime.now().isoformat(timespec="seconds")

        texto = msg.text or ""
        if texto.startswith("/"):
            # /ask@NeoBot -> /ask
            comando = texto.split()[0].split("@")[0].lower()
            contagens = info.setdefault("command_counts", {})
            contagens[comando] = int(contagens.get(comando) or 0) + 1

        _stats_dirty = True
    except Exception:  # nunca atrapalha a conversa
        logger.warning("/stats: falha a registar a mensagem", exc_info=True)


def _plural(n: int, singular: str, plural: str) -> str:
    return f"{n} {singular if n == 1 else plural}"


def _md_escape(texto: str) -> str:
    """Escapa o Markdown legado do Telegram (nomes podem ter _ * ` [ ])."""
    return re.sub(r"([_*`\[\]])", r"\\\1", texto or "")


def _stats_nome(info: dict) -> str:
    username = (info.get("username") or "").strip()
    if username:
        return f"@{username}"
    nome = " ".join(p for p in [info.get("first_name") or "", info.get("last_name") or ""] if p).strip()
    return nome or "Anónimo"


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Mostra as estatísticas de participação registadas pelo NEOBOT."""
    data = await _stats()
    utilizadores = sorted(
        (data.get("users") or {}).items(),
        key=lambda kv: int(kv[1].get("message_count") or 0),
        reverse=True,
    )
    total_mensagens = sum(int(info.get("message_count") or 0) for _, info in utilizadores)
    total_comandos = sum(
        sum(int(v or 0) for v in (info.get("command_counts") or {}).values())
        for _, info in utilizadores
    )

    linhas = [
        "📊 *ESTATÍSTICAS DO GRUPO — NEOBOT*",
        "",
        f"🗓️ Período: desde {_md_escape(str(data.get('last_reset')))}",
        f"📝 Total de mensagens processadas: {total_mensagens}",
        f"💬 Total de comandos NEOBOT: {total_comandos}",
        "",
        "🏆 *Top 10 utilizadores mais ativos*",
        "",
    ]
    ativos = [(u, i) for u, i in utilizadores if int(i.get("message_count") or 0) > 0][:10]
    if not ativos:
        linhas.append("_Ainda não há mensagens registadas._")
    for posicao, (_, info) in enumerate(ativos, 1):
        mensagens = int(info.get("message_count") or 0)
        comandos = sum(int(v or 0) for v in (info.get("command_counts") or {}).values())
        linhas.append(
            f"{posicao}. *{_md_escape(_stats_nome(info))}* — "
            f"{_plural(mensagens, 'mensagem', 'mensagens')}, "
            f"{_plural(comandos, 'comando NEOBOT', 'comandos NEOBOT')}"
        )

    globais: dict[str, int] = {}
    for _, info in utilizadores:
        for comando, contagem in (info.get("command_counts") or {}).items():
            globais[comando] = globais.get(comando, 0) + int(contagem or 0)
    top_globais = sorted(globais.items(), key=lambda kv: kv[1], reverse=True)[:5]

    linhas += ["", "💡 *Top 5 comandos NEOBOT globais*", ""]
    if not top_globais:
        linhas.append("_Sem comandos contados ainda._")
    for posicao, (comando, contagem) in enumerate(top_globais, 1):
        linhas.append(f"{posicao}. *{_md_escape(comando)}* — {_plural(contagem, 'uso', 'usos')}")

    try:
        inicio = datetime.strptime(str(data.get("last_reset")), "%Y-%m-%d")
        proximo = (inicio + timedelta(days=_STATS_PERIOD_DAYS)).strftime("%d/%m/%Y")
        linhas += ["", f"🔄 Próximo reset: {proximo}"]
    except ValueError:
        pass

    await update.message.reply_text("\n".join(linhas), parse_mode="Markdown")


def _admins() -> set:
    """IDs do Telegram autorizados a mexer nas estatísticas (NEOBOT_ADMIN_ID)."""
    ids = set()
    for parte in re.split(r"[,;\s]+", os.environ.get("NEOBOT_ADMIN_ID", "")):
        parte = parte.strip()
        if parte.lstrip("-").isdigit():
            ids.add(int(parte))
    return ids


def _e_admin(user: object) -> bool:
    """Reservado: sem NEOBOT_ADMIN_ID configurado, ninguém consegue usar o comando."""
    ids = _admins()
    return bool(ids) and user is not None and getattr(user, "id", None) in ids


async def cmd_resetstats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Zera os contadores e abre um novo período — só para os admins configurados."""
    global _stats_dirty
    if not _admins():
        await update.message.reply_text(
            "🔒 O `/resetstats` está reservado e ainda sem administrador configurado "
            "(variável `NEOBOT_ADMIN_ID`).",
            parse_mode="Markdown",
        )
        return
    if not _e_admin(update.effective_user):
        await update.message.reply_text(
            "🔒 Só o administrador do NEOBOT pode usar o `/resetstats`.", parse_mode="Markdown"
        )
        return
    data = await _stats()
    _stats_zero(data)
    _stats_dirty = False
    await _stats_save(data)
    await update.message.reply_text(
        "✅ Estatísticas resetadas para um novo período!\n"
        f"📅 Próximo reset automático daqui a {_STATS_PERIOD_DAYS} dias.",
        parse_mode="Markdown",
    )


async def _post_init(app: Application) -> None:
    """Regista o menu de comandos no Telegram e lança o keepalive."""
    try:
        await app.bot.set_my_commands(
            [
                BotCommand("start", "Menu principal"),
                BotCommand("ajuda", "Lista de comandos"),
                BotCommand("iptv", "IPTV: estado e categorias 📡"),
                BotCommand("canal", "Procurar canais IPTV 📺"),
                BotCommand("webcams", "Webcams ao vivo 📷"),
                BotCommand("ask", "Perguntar à IA"),
                BotCommand("google", "Pesquisar na internet"),
                BotCommand("news", "Notícias"),
                BotCommand("wiki", "Wikipédia"),
                BotCommand("meteo", "Meteorologia"),
                BotCommand("cinema", "Filmes em cartaz"),
                BotCommand("torrent", "Procurar torrents"),
                BotCommand("download", "Descarregar vídeo de um link"),
                BotCommand("mp3", "Extrair áudio de um link"),
                BotCommand("radio", "Rádios portuguesas"),
                BotCommand("streamhub", "Sites de streaming"),
                BotCommand("kodi", "Kodi + NEO IPTV 🎬"),
                BotCommand("capcut", "Alternativas ao CapCut 🎬"),
                BotCommand("voz", "Voz pt-PT: lê o teu texto 🎙"),
                BotCommand("audio", "Pergunta e ouve a resposta 🎙"),
                BotCommand("hora", "Que horas são"),
                BotCommand("opencode", "OpenCode: tarefa de código 🤖"),
                BotCommand("stats", "Estatísticas de participação 📊"),
            ]
        )
    except Exception:
        logger.warning("Não consegui registar o menu de comandos", exc_info=True)
    app.create_task(_keepalive_loop(app))
    app.create_task(_stats_flush_loop())


def main() -> None:
    _load_env()
    _acquire_instance_lock()
    token = os.environ.get("NEOBOT_TOKEN", "").strip()
    if not token:
        logger.error("NEOBOT_TOKEN não definido! Exporta a variável de ambiente ou cria um ficheiro .env")
        raise SystemExit(1)

    # Diagnóstico do /opencode: resolve já o modelo válido (evita atraso no
    # primeiro comando e torna visível nos logs do Actions que modelo corre)
    bin_oc = _opencode_bin()
    if bin_oc:
        try:
            logger.info("OpenCode: %s · modelo %s", bin_oc, _opencode_model(bin_oc) or "(do CLI)")
        except Exception:
            logger.warning("Não consegui resolver o modelo do OpenCode", exc_info=True)

    # read_timeout generoso: um "TimedOut" no polling não deve matar o processo
    app = (
        Application.builder()
        .token(token)
        .get_updates_read_timeout(60.0)
        .get_updates_write_timeout(60.0)
        .get_updates_connect_timeout(60.0)
        .post_init(_post_init)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("ajuda", cmd_ajuda))
    app.add_handler(CommandHandler("help", cmd_ajuda))
    app.add_handler(CommandHandler("piada", cmd_piada))
    app.add_handler(CommandHandler("google", cmd_google))
    app.add_handler(CommandHandler("ask", cmd_ask))
    app.add_handler(CommandHandler("news", cmd_news))
    app.add_handler(CommandHandler("wiki", cmd_wiki))
    app.add_handler(CommandHandler("image", cmd_img))
    app.add_handler(CommandHandler("audio", cmd_audio))
    app.add_handler(CommandHandler("meteo", cmd_meteo))
    app.add_handler(CommandHandler("youtube", cmd_youtube))
    app.add_handler(CommandHandler("crypto", cmd_crypto))
    app.add_handler(CommandHandler("cinema", cmd_cinema))
    app.add_handler(CommandHandler("estreias", cmd_estreias))
    app.add_handler(CommandHandler("imdb", cmd_imdb))
    app.add_handler(CommandHandler("play", cmd_play))
    app.add_handler(CommandHandler("ipinfo", cmd_ipinfo))
    app.add_handler(CommandHandler("ipscan", cmd_ipscan))
    app.add_handler(CommandHandler("iplookup", cmd_iplookup))
    app.add_handler(CommandHandler("phone", cmd_phone))
    app.add_handler(CommandHandler("torrent", cmd_torrent))
    app.add_handler(CommandHandler("download", cmd_download))
    app.add_handler(CommandHandler("mp3", cmd_mp3))
    app.add_handler(CommandHandler("radio", cmd_radio))
    app.add_handler(CommandHandler("music", cmd_music))
    app.add_handler(CommandHandler("video", cmd_video))
    app.add_handler(CommandHandler("streamhub", cmd_streamhub))
    app.add_handler(CommandHandler("capcut", cmd_capcut))
    app.add_handler(CommandHandler("kodi", cmd_kodi))
    app.add_handler(CommandHandler("voz", cmd_voz))
    # Nota de voz/áudio recebida (sem comando): transcreve e responde em voz pt-PT
    app.add_handler(MessageHandler((filters.VOICE | filters.AUDIO) & ~filters.COMMAND, ao_receber_voz))
    app.add_handler(CommandHandler("iptv", cmd_iptv))
    app.add_handler(CommandHandler("canal", cmd_canal))
    app.add_handler(CommandHandler("webcams", cmd_webcams))
    app.add_handler(CommandHandler("opencode", cmd_opencode))
    app.add_handler(CommandHandler("opencode_iniciar", cmd_opencode_iniciar))
    app.add_handler(CommandHandler("opencode_continuar", cmd_opencode_continuar))
    app.add_handler(CommandHandler("opencode_status", cmd_opencode_status))
    # Aliases curtos (o Telegram não aceita '-' em comandos)
    app.add_handler(CommandHandler("oc", cmd_opencode))
    app.add_handler(CommandHandler("oci", cmd_opencode_iniciar))
    app.add_handler(CommandHandler("occ", cmd_opencode_continuar))
    app.add_handler(CommandHandler("ocs", cmd_opencode_status))

    # /stats e /resetstats — participação contada no grupo -1, antes de tudo e
    # sem prender a mensagem (os handlers do grupo 0 continuam a correr).
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("resetstats", cmd_resetstats))
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE, rastrear_participacao), group=-1)

    # Responde quando alguém escreve 'neobot' numa mensagem de grupo (sem slash)
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND, neobot_mention))

    # Log handler errors without crashing the bot (network blips, API hiccups)
    async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        logger.error("Handler error:", exc_info=context.error)

    app.add_error_handler(_on_error)

    logger.info("🤖 NEOBOT a arrancar...")
    public_url = _public_url()
    if public_url:
        # ☁️ Cloud: modo webhook — cada mensagem do Telegram é tráfego HTTP que
        # chega ao serviço (mantém instâncias grátis acordadas e é mais rápido).
        # O health_path embutido do PTB responde 200 em /healthz para os probes.
        port = int(os.environ.get("PORT", "7860"))
        logger.info("Modo webhook em %s (porta %s)", public_url, port)
        app.run_webhook(
            listen="0.0.0.0",
            port=port,
            url_path=token,
            webhook_url=f"{public_url}/{token}",
            health_path="healthz",
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=True,
        )
    else:
        # 💻 Local: polling + servidor de saúde próprio na mesma porta
        _start_health_server()
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    # Supervisor: se o polling morrer por rede (TimedOut, ConnectionError...),
    # o bot reinicia sozinho em vez de ficar morto até alguém o arrancar de novo.
    import sys as _sys
    tentativa = 0
    while True:
        tentativa += 1
        try:
            if tentativa > 1:
                logger.warning("NEOBOT: tentativa de arranque nº %d", tentativa)
            main()
        except KeyboardInterrupt:
            logger.info("NEOBOT: parado pelo utilizador (Ctrl+C)")
            _sys.exit(0)
        except SystemExit:
            raise
        except Exception:
            logger.exception("NEOBOT: crash inesperado — a reiniciar em 15s")
            time.sleep(15)
