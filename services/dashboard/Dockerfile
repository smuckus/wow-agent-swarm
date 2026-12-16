FROM python:3.12-slim
WORKDIR /app
COPY src/wowswarm/dashboard /app/wowswarm/dashboard
USER 65534:65534
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
EXPOSE 8091
CMD ["python", "-m", "wowswarm.dashboard"]
