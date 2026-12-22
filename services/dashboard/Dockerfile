FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
WORKDIR /app
RUN pip install --no-cache-dir Pillow==13.0.0
COPY src/wowswarm/dashboard /app/wowswarm/dashboard
USER 65534:65534
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
EXPOSE 8091
CMD ["python", "-m", "wowswarm.dashboard"]
