# Mise à jour nocturne des packs sur Harbour (stack host-harbour/telmi-podcasts du dépôt homelab).
# Les données (MP3, packs, podcasts.json, intros/, modèle de voix, cache des voix) sont toutes
# sur le NAS, montées en /data : l'image ne contient que le code.
FROM python:3.11-slim

# ffmpeg : conversions et coupes ; Liberation Sans Bold remplace Helvetica (macOS seulement)
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fonts-liberation tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    # Le conteneur tourne sous l'uid du NAS, sans compte : HOME doit exister et être inscriptible
    HOME=/tmp \
    TELMI_DATA=/data \
    # Le .onnx vient de Telmi Sync : à copier une fois sur le NAS avec son .onnx.json
    TELMI_MODELS=/data/piper_models \
    TELMI_TTS_CACHE=/data/.cache/tts \
    TELMI_FONT=/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY *.py web.css cut.js card.js cover.js nightly.sh ./
RUN chmod +x nightly.sh

CMD ["./nightly.sh"]
