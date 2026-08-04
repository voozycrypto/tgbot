FROM python:3.11-slim

# tesseract-ocr нужен для распознавания текста на скриншотах чеков (OCR).
# tesseract-ocr-rus — русский язык распознавания.
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    tesseract-ocr-rus \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Бот работает через long polling (сам стучится в Telegram),
# отдельного веб-порта ему не нужно.
CMD ["python", "bot.py"]
