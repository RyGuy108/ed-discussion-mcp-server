FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py ./
RUN useradd --system app
USER app
# Hosted mode. Needs ED_API_TOKEN, ED_MCP_PUBLIC_URL and ED_MCP_OWNER_PASSWORD; listens on $PORT.
CMD ["python", "server.py", "--transport", "http"]
