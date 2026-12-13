FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PATH=/app/.venv/bin:$PATH

COPY pyproject.toml uv.lock ./
RUN python -m pip install --no-cache-dir uv==0.13.1 && uv sync --locked --no-dev --no-install-project --no-cache

COPY .streamlit/config.toml .streamlit/config.toml
COPY eth_minute/*.py eth_minute/
