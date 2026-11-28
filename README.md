# 🤖 NEOBOT

Assistente multiuso para Telegram, em Python (`python-telegram-bot`), a falar português de Portugal.
Pesquisa na web, responde por voz, gera imagens, música e vídeo, serve IPTV, descarrega media — e corre
24/7 de graça em GitHub Actions.

> 39 comandos + 5 atalhos (`/help`, `/oc`, `/oci`, `/occ`, `/ocs`), resposta a notas de voz e menção
> `neobot` em grupos.

## Comandos

### IA, voz e geração

| Comando | O que faz |
|---|---|
| `/start` | Boas-vindas e menu principal |
| `/ajuda` (`/help`) | Lista de comandos |
| `/piada` | Piada aleatória (filosófica, informática ou de hackers) |
| `/ask <pergunta>` | Pergunta à IA com pesquisa web — OpenCode Zen como motor, Groq em fallback. Também aceita responder a uma mensagem com `/ask` |
| `/audio <pergunta>` | Igual ao `/ask`, mas responde em voz pt-PT |
| `/voz <texto>` | Converte texto em voz de Portugal (`/voz boa noite`, `/voz raquel olá!`) |
| *(nota de voz)* | Envia um clip de voz sem comando: transcreve (Whisper) e responde em áudio |
| `/image <prompt>` | Gera imagem — motores locais (WebUI A1111, Diffusers, stable-diffusion.cpp) quando estão configurados; HF `Z-Image-Turbo` e Pollinations em fallback |
| `/music <tema>` | Música original: Lyria (Gemini) → ACE-Step → YuE (HF Spaces, cantada) e MusicGen (AudioCraft) instrumental até 30 s |
| `/video <prompt>` | Vídeo texto→vídeo (Wan2.2 via HF Inference Providers → CogVideoX-5B → LTX-Video destilado; Veo como alternativa). A responder a uma imagem, anima-a (Wan2.2 I2V Lightning) |
| `/opencode <tarefa>` (`/oc`) | Corre uma tarefa de código no OpenCode CLI local, com modelo free do Zen |
| `/opencode_iniciar` (`/oci`) | Abre uma sessão OpenCode contínua (uma por utilizador) |
| `/opencode_continuar <pedido>` (`/occ`) | Continua a sessão (`opencode run --continue`) |
| `/opencode_status` (`/ocs`) | Estado da sessão OpenCode |

### Informação e pesquisa

| Comando | O que faz |
|---|---|
| `/google <pesquisa>` | Pesquisa na internet com resumo por IA |
| `/news [tema]` | Notícias da atualidade |
| `/wiki <termo>` | Pesquisa na Wikipédia |
| `/meteo [cidade]` | Meteorologia (Open-Meteo) |
| `/youtube <pesquisa>` | Resultados do YouTube |
| `/crypto [moeda]` | Cotações de criptomoedas |
| `/cinema` | Filmes em cartaz |
| `/estreias` | Estreias da semana |
| `/imdb <título>` | Informação de um filme/série |
| `/play <url IMDb>` | Link de streaming a partir de um URL do IMDb |

### Rede e segurança

| Comando | O que faz |
|---|---|
| `/ipinfo <ip\|domínio>` | Geolocalização e dono de um IP ou domínio |
| `/ipscan <ip>` | Portas abertas de um IP |
| `/iplookup <ip>` | DNS inverso |
| `/phone <número>` | Operadora, tipo e região de um número (`/phone +351912345678`) |

### Media

| Comando | O que faz |
|---|---|
| `/download <url>` | Descarrega vídeo (YouTube, TikTok…) com o motor Seal: yt-dlp nightly + aria2c + ffmpeg + deno |
| `/mp3 <url>` | Extrai o áudio de um link |
| `/torrent <termo>` | Procura torrents em índices públicos |
| `/radio` | Rádios portuguesas + rádio parceira HellGate |

### IPTV e streaming

| Comando | O que faz |
|---|---|
| `/iptv [filtro]` | Estado da playlist e categorias; `/iptv validar <cat>` valida os streams de uma categoria |
| `/canal <nome>` | Procura canais por nome/categoria; `/canal 2` apanha o 2.º resultado anterior |
| `/webcams [categoria]` | Webcams ao vivo (`/webcams beach`) |
| `/streamhub [categoria]` | Lista de referência de sites de streaming (filmes, séries, IPTV) |
| `/kodi` | Kodi: download oficial, repositório NEO IPTV e player |
| `/capcut [pc\|web]` | Alternativas grátis ao CapCut, com downloads diretos |

### Estatísticas

| Comando | O que faz |
|---|---|
| `/stats` | Estatísticas de participação: mensagens e comandos por utilizador, top 10 mais ativos, top 5 comandos globais e data do próximo reset |
| `/resetstats` | Zera os contadores e abre um novo período — **reservado** aos IDs de `NEOBOT_ADMIN_ID` |

Todas as mensagens são contadas (os bots não), assim como os comandos `/…` escritos por cada pessoa —
inclusive na forma `/ask@NeoBot`. O período fecha sozinho **30 dias** depois do último reset.

### Em grupos

Escrever `neobot` numa mensagem de grupo (sem `/`) devolve uma saudação com o atalho para `/ajuda`.

## Como funciona

### Onde corre

Tudo vive no workflow [`.github/workflows/neobot.yml`](.github/workflows/neobot.yml), num repositório
público (minutos de Actions ilimitados). Cada execução faz checkout, instala Python 3.12, `ffmpeg`,
`aria2`, `deno`, as dependências de `requirements.txt` e o OpenCode CLI, e por fim lança
`python -X utf8 bot.py`.

O GitHub mata qualquer job às **6 horas**, por isso cada execução é um turno.

### Handover entre turnos

O próprio job pede a execução seguinte via `workflow_dispatch` **5h20 depois de arrancar** (usa
`GITHUB_TOKEN` com `actions: write` — `workflow_dispatch` é a exceção documentada em que o token
consegue criar runs). Com `concurrency: neobot` + `cancel-in-progress`, a execução nova mata a antiga,
garantindo **uma só instância** e nunca dois processos no mesmo token.

O `cron: "25 */6 * * *"` é apenas rede de segurança: o agendador do GitHub atrasa execuções agendadas
em horas (já se observaram intervalos reais de 7h a 14h entre arranques), pelo que não serve como
mecanismo principal. Com o handover, o intervalo morto é só o arranque da nova execução (~2–3 min).

### Ligação ao Telegram

- **Polling** (predefinido): `run_polling`, com timeouts de leitura/escrita/conexão a 60 s para que um
  `TimedOut` da rede não derrube o processo.
- **Webhook**: se `RENDER_EXTERNAL_URL` ou `KOYEB_PUBLIC_DOMAIN` estiverem definidos (Render/Koyeb),
  arranca em modo webhook na porta `PORT` (7860), com `url_path` igual ao token e health check em `/healthz`.
- Em polling é ainda levantado um pequeno servidor de saúde na mesma porta.

### Robustez

- `.neobot.lock` (criado com `O_EXCL`) impede duas instâncias com o mesmo token — evita o `409 Conflict`
  do Telegram.
- Supervisor no `if __name__ == "__main__"`: qualquer exceção inesperada é registada e o bot reinicia
  passados 15 s, em vez de ficar morto.
- `add_error_handler` registra erros de handler sem matar o processo.
- Keepalive: self-ping a `/healthz` a cada 5 minutos.

### Estado

Sessões OpenCode e contadores de rate-limit vivem **em memória**: perdem-se em cada handover. Não há
base de dados nem ficheiros persistentes.

A exceção é o `/stats`: o runner é efémero, por isso a participação é guardada em
`data/participation.json`, **no ramo `stats`** do repositório, através da API de conteúdos do GitHub
(`GITHUB_TOKEN` com `contents: write`). Fica fora do `main` de propósito: as gravações periódicas do
bot nunca colidem com pushes de código nem sujam o histórico. O ramo é criado automaticamente a partir
do `main` na primeira gravação.

O estado vive em memória e é gravado a cada 15 minutos quando há alterações, mais uma vez no arranque
e imediatamente no `/resetstats` — o que perde no máximo o último quarto de hora se o turno for cortado.
Cada gravação deixa `last_boot` no ficheiro, o que serve de prova de que o runner conseguiu escrever.
Essas gravações são feitas pelo bot do GitHub Actions, que não dispara o workflow, logo não reiniciam o
bot. A correr em casa (sem `GITHUB_REPOSITORY`/token) o mesmo ficheiro é usado localmente.

## Configuração

### Variáveis de ambiente

| Variável | Obrigatória | Para que serve |
|---|---|---|
| `NEOBOT_TOKEN` | **sim** | Token do bot, obtido no [@BotFather](https://t.me/BotFather) |
| `GROQ_API_KEY` | recomendada | `/ask`, `/news`, `/google`; tradução de prompts do `/video` |
| `HF_TOKEN` | recomendada | `/image`, `/music`, `/video`, transcrição Whisper (Inference Providers + quota ZeroGPU) |
| `NEOBOT_HF_TOKENS` | opcional | Tokens HF extra, para rodar a quota quando a principal esgota |
| `GEMINI_API_KEY` | opcional | Lyria (`/music`) e Veo (`/video`) |
| `OPENROUTER_API_KEY` | opcional | Passada pelo workflow para o `/opencode` |
| `SD_WEBUI_URL` | opcional | `/image`: WebUI (AUTOMATIC1111) arrancada com `--api` (ex.: `http://127.0.0.1:7860`) |
| `SD_DIFFUSERS_MODEL` | opcional | `/image`: modelo do diffusers (ex.: `stabilityai/sdxl-turbo`); exige `diffusers` e `torch` |
| `SD_CPP_BIN` / `SD_CPP_MODEL` | opcional | `/image`: executável `sd-cli` e pesos do stable-diffusion.cpp |
| `IMAGE_NEGATIVE`, `SD_*_PASSOS` … | opcional | Afinação dos motores de imagem (prompt negativo, passos, largura/altura) |
| `MUSICGEN_MODEL` | opcional | `/music`: modelo do AudioCraft (predefinição `facebook/musicgen-small`); exige `audiocraft` em Python 3.9-3.11 |
| `PORT` | opcional | Porta do servidor de saúde/webhook (predefinição `7860`) |
| `RENDER_EXTERNAL_URL` / `KOYEB_PUBLIC_DOMAIN` | opcional | Ativam o modo webhook com essa URL pública |
| `GROQ_MODEL` | opcional | Modelo Groq (predefinição `openai/gpt-oss-120b`) |
| `ASK_RATE_LIMIT` / `ASK_RATE_WINDOW` | opcional | Limite do `/ask` por janela em segundos (predefinição 5 / 60) |
| `WHISPER_MODEL` | opcional | Modelo de transcrição (predefinição `whisper-large-v3-turbo`) |
| `NEOBOT_STATE_TOKEN` | opcional | Token usado pelo `/stats` para gravar no repositório; por omissão usa o `GITHUB_TOKEN` do Actions |
| `NEOBOT_STATE_BRANCH` | opcional | Ramo onde fica o estado do `/stats` (predefinição `stats`) |
| `NEOBOT_STATE_BRANCH_FROM` | opcional | Ramo de onde o ramo de estado é criado (predefinição `main`) |
| `NEOBOT_ADMIN_ID` | recomendada | ID(s) do Telegram autorizados a usar o `/resetstats`, separados por vírgulas. **Vazio = ninguém pode usar o comando.** No Actions: variável do repositório `NEOBOT_ADMIN_ID` (Settings → Secrets and variables → Actions → Variables) |
| `GROQ_SYSTEM_PROMPT`, `GOOGLE_SYSTEM_PROMPT`, `NEWS_SYSTEM_PROMPT` | opcional | Override dos prompts de sistema |

Os segredos do bot vivem em **Settings → Secrets and variables → Actions**: `NEOBOT_TOKEN`,
`GROQ_API_KEY`, `HF_TOKEN`, `NEOBOT_HF_TOKENS`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`.
O handover usa `github.token` e as permissões declaradas no workflow — não precisa de segredo extra.

### Correr localmente (Windows)

```bash
py -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

# .env na raiz do projeto, com NEOBOT_TOKEN=... (e as chaves opcionais acima)
py bot.py
```

Sem `RENDER_EXTERNAL_URL`/`KOYEB_PUBLIC_DOMAIN` arranca em polling. Para parar: `Ctrl+C`
(o lock é libertado no `atexit`).

### Motores de imagem (`/image`)

O `/image` percorre os motores por ordem e fica com o primeiro que responder:

1. **WebUI (AUTOMATIC1111)** — define `SD_WEBUI_URL`. Arranca a WebUI com `--api` e o bot
   chama `POST /sdapi/v1/txt2img`. Com autenticação, usa `SD_WEBUI_AUTH=utilizador:password`.
2. **Diffusers** — define `SD_DIFFUSERS_MODEL` (ex.: `stabilityai/sdxl-turbo`,
   `black-forest-labs/FLUX.1-schnell`) e instala `diffusers` + `torch`. O pipeline fica em
   memória depois do primeiro pedido; modelos *turbo/schnell/lightning* usam 4 passos e
   guidance 0 automaticamente.
3. **stable-diffusion.cpp** — define `SD_CPP_BIN` (o `sd-cli` dos
   [releases](https://github.com/leejet/stable-diffusion.cpp/releases)) e `SD_CPP_MODEL`
   (`.safetensors`, `.gguf` ou `.ckpt`). Corre por subprocesso, em CPU ou GPU; modelos com
   vários ficheiros (FLUX, Qwen) passam os encoders extra em `SD_CPP_ARGS`.
4. **Nuvem** — HF Inference (`Z-Image-Turbo`, precisa de `HF_TOKEN`) e, em último recurso,
   Pollinations (sem chave nenhuma).

Os três primeiros são locais: só entram na lista se o software e as variáveis existirem, por
isso sem nada montado o comportamento continua a ser o antigo. No GitHub Actions não há GPU
nem estes binários — aí o `/image` continua a sair pela HF e pelo Pollinations.

Exemplo (Linux) com SD 1.5 no stable-diffusion.cpp:

```bash
curl -L -O https://huggingface.co/stable-diffusion-v1-5/stable-diffusion-v1-5/resolve/main/v1-5-pruned-emaonly.safetensors
export SD_CPP_MODEL="$PWD/v1-5-pruned-emaonly.safetensors"
export SD_CPP_BIN="/opt/stable-diffusion.cpp/bin/sd-cli"
```

### Música (`/music`)

A cadeia é **Lyria** (Gemini, cantada) → **ACE-Step** (HF Space, cantada) → **YuE** (HF Space,
cantada) → **MusicGen** (AudioCraft, instrumental). Os três primeiros dependem de chave e
quota; o MusicGen corre local:

```bash
# Python 3.9-3.11: o audiocraft fixa torch==2.1.0, que não tem wheels para 3.12
pip install audiocraft
export MUSICGEN_MODEL=facebook/musicgen-small   # ou musicgen-medium / musicgen-large
```

O modelo fica em memória depois do primeiro pedido e cada clipe vai de 5 a 30 s (o máximo do
MusicGen). O bot pede sempre instrumental, porque o MusicGen não canta letras.

**Verificado** com `facebook/musicgen-small` em CPU: clipe de 5 s, 32 kHz, mono, com áudio
real. Nessa máquina (Python 3.12) o pacote não instala pelo caminho normal — foi preciso
`pip install --no-deps audiocraft` com torch 2.5, mais `hydra-core`, `spacy`, `encodec`,
`transformers<5` e um shim para o `xformers`, que o audiocraft importa sem alternativa.
Por isso, **no GitHub Actions (Python 3.12) o MusicGen local não entra**: o `/music` fica-se
pelo Lyria/ACE-Step/YuE e o passo de diagnóstico imprime `AUDIOCRAFT_AUSENTE`.

## Estrutura

| Ficheiro | Papel |
|---|---|
| `bot.py` | Todo o bot: handlers, motores de IA, voz, media e IPTV (~4,6 mil linhas) |
| `iptv.py` | Módulo IPTV — Rebel Pirate TV, SportOnline (25 canais) e TV Garden (por país) |
| `rebel.m3u` | Playlist Rebel gerada (canais `.m3u8` + páginas `#WEB`) |
| `webcams.json` | Catálogo de webcams por categoria |
| `data/participation.json` | Estado do `/stats` — vive no ramo `stats`, não no `main` (ignorado no git local) |
| `gerar_rebel_m3u.py` | Regenera `rebel.m3u` |
| `gerar_webcams.py` | Regenera `webcams.json` |
| `.github/workflows/neobot.yml` | Hospedagem 24/7 e handover |

Workflows de diagnóstico, todos por `workflow_dispatch` manual: `mp3-test`, `mp3-full-test`,
`music-test`, `video-test`, `seal-test`, `cpu-studio-test`.

## Limites conhecidos

- **Não é um SLA 24/7**: depende do GitHub Actions, com turnos de 6h e ~2–3 min de paragem no handover.
  Se a cadeia se partir (por exemplo, falha a instalar dependências), o bot volta no cron seguinte.
- Quotas gratuitas: créditos HF, ZeroGPU e Gemini podem esgotar — os comandos de geração caem para o
  motor seguinte ou respondem com aviso.
- `/ask` tem rate-limit por utilizador.
- Sem estado persistente entre turnos.
- Comandos que dependem de sites de terceiros (cinema, torrents, IPTV, downloads) podem falhar quando a
  fonte muda ou bloqueia os IPs da cloud.
