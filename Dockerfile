FROM python:3.13-slim
RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .
USER app
EXPOSE 8000
CMD ["python", "server.py"]
