# The Sentinel console: Next.js built as a standalone server, run as a non-root user.
FROM node:20-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci
COPY . .
# Inlined into the browser bundle at build time. Empty (the default, the GKE image): the console calls the API
# on its own origin. docker-compose builds with http://localhost:8000.
ARG NEXT_PUBLIC_API_URL=""
ENV NEXT_PUBLIC_API_URL=$NEXT_PUBLIC_API_URL NEXT_TELEMETRY_DISABLED=1
RUN npm run build

FROM node:20-alpine
WORKDIR /app
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 PORT=3000 HOSTNAME=0.0.0.0
RUN adduser -D -H -u 10001 console
COPY --from=build --chown=10001 /app/.next/standalone ./
COPY --from=build --chown=10001 /app/.next/static ./.next/static
COPY --from=build --chown=10001 /app/public ./public
USER 10001
EXPOSE 3000
CMD ["node", "server.js"]
