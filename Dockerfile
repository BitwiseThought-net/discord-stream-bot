FROM python:3.11-slim

# Prevent Python from writing cached compiled .pyc tracks onto the container image
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# Install system dependencies, including Rust, Cargo, ALSA, SoX, usbutils, and RTL-SDR packages
RUN apt-get update && apt-get install -y \
    ffmpeg \
    alsa-utils \
    usbutils \
    build-essential \
    libffi-dev \
    cargo \
    rustc \
    cmake \
    git \
    pkg-config \
    libusb-1.0-0-dev \
    libasound2-dev \
    sox \
    libsox-fmt-all \
    rtl-sdr \
    librtlsdr-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python requirements including PyNaCl, encryption tools, and davey protocol layers.
# davey is pinned below 0.2: davey 0.2.0 (2026-11-01) stopped updating keys inside
# process_welcome()/process_commit() and requires prepare_transition()/execute_transition(),
# which discord.py 2.7.1 never calls -> DAVE session never 'ready' -> audio sent unencrypted
# and silently dropped by Discord clients. See memory/05-silent-stream-outage-diagnosis.md.
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir discord.py PyNaCl "davey>=0.1.7,<0.2" prometheus-client pytest pytest-cov numpy

# Copy the application repository files into the image workspace layer
COPY . .

# Expose our structural state storage folder for volume hooks
RUN mkdir -p /data

# Run the script
CMD ["python", "bot.py"]
