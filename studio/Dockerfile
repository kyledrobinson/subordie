# SuborDie Studio - production image.
# Build from the DEPLOY folder (the one holding app.py), with Studio in a "studio" subfolder:
#     docker build -f studio\Dockerfile -t subordie-studio:local E:\subordie-deploy
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    SUBORDIE_CORE_DIR=/app

WORKDIR /app

COPY requirements.txt ./

# CPU-only PyTorch, same as the current live image.
RUN python -m pip install --upgrade pip \
    && python -m pip install --index-url https://download.pytorch.org/whl/cpu torch \
    && python -m pip install -r requirements.txt

COPY . ./

CMD ["python", "studio/studio.py"]
