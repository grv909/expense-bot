FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py categorizer.py insights.py msgparser.py ./
CMD ["python", "bot.py"]
