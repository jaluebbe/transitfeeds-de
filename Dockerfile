FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY loggers/*.py loggers/*.html ./
CMD ["python", "-u", "delfi_logger.py"]
