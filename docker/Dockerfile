FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install dependencies before copying source — leverages Docker layer cache.
# The package metadata is enough to resolve dependencies; the editable install
# is finalised once the source is copied in.
COPY pyproject.toml README.md ./
RUN mkdir -p incident_commander api config \
    && touch incident_commander/__init__.py api/__init__.py config/__init__.py \
    && pip install -e "."

COPY . .

# Re-run so the editable install sees the real package tree.
RUN pip install -e "."

EXPOSE 8000

CMD ["python", "main.py"]
