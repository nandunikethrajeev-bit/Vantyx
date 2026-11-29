# VANTYX Production Docker Image
# Multi-stage / optimized Python 3.12 slim image with FFmpeg and audio/video tools

FROM python:3.12-slim

# Prevent Python from writing .pyc files and enable unbuffered streaming logs
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/backend \
    PORT=8000

# Install system dependencies (FFmpeg, ffprobe, libpq for PostgreSQL, curl for health checks)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libpq-dev \
    gcc \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Set working directory inside container
WORKDIR /app

# Copy dependency requirements first to leverage Docker layer caching
COPY backend/requirements.txt /app/backend/requirements.txt

# Install Python dependencies
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r /app/backend/requirements.txt

# Copy the backend source code and essential project files
COPY backend /app/backend
COPY data /app/data
COPY storage /app/storage

# Switch working directory to backend so relative imports and app module resolve cleanly
WORKDIR /app/backend

# Create runtime directories for media processing and exports if not present
RUN mkdir -p /app/backend/data/media /app/backend/data/exports /app/data/media /app/data/exports

# Expose default port
EXPOSE 8000

# Healthcheck probe using Render's /api/v1/health endpoint
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:${PORT:-8000}/api/v1/health || exit 1

# Start Uvicorn bound to 0.0.0.0 and dynamically assigned $PORT
# Using shell form to ensure environment variable expansion for ${PORT:-8000}
CMD uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}
