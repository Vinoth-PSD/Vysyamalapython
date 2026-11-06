
# Python 3.11 base image
FROM python:3.11-slim-bookworm

# Python environment settings
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# Application directory
WORKDIR /app

# Install system dependencies for WeasyPrint and wkhtmltoimage
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    gcc \
    pkg-config \
    libglib2.0-0 \
    libcairo2 \
    libpango-1.0-0 \
    libpangoft2-1.0-0 \
    libpangocairo-1.0-0 \
    libgdk-pixbuf-2.0-0 \
    libffi8 \
    shared-mime-info \
    fonts-dejavu-core \
    libxrender1 \
    libxext6 \
    libfontconfig1 \
    libx11-6 \
    libjpeg62-turbo \
    libpng16-16 \
    libfreetype6 \
    wkhtmltopdf \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies
COPY requirements.txt .

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# Copy application source code
COPY . .

# Create a compatible path for the existing wkhtmltoimage configuration
RUN mkdir -p /app/bin \
    && ln -sf /usr/bin/wkhtmltoimage /app/bin/wkhtmltoimage

# Verify WeasyPrint and wkhtmltoimage dependencies
RUN which wkhtmltoimage \
    && wkhtmltoimage --version \
    && python -c "import weasyprint; print('WeasyPrint installed successfully')"

# Application port
EXPOSE 8000

# Start Django ASGI application
CMD ["gunicorn", "user_api.asgi:application", \
     "-k", "uvicorn.workers.UvicornWorker", \
     "--bind", "0.0.0.0:8000", \
     "--workers", "3", \
     "--timeout", "120"]