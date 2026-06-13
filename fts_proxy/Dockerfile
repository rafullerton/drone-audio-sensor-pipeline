FROM nginx:1.27-alpine
# Security: pull latest patched Alpine packages (OS-level CVEs).
RUN apk --no-cache upgrade
COPY nginx.conf /etc/nginx/nginx.conf
EXPOSE 8081
