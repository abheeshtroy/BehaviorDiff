FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir "pymysql>=1.1"
COPY app.py seed.sql ./
CMD ["python", "app.py"]
