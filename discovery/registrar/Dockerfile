# Registrador de TINT (ADR 0036): mantiene en Consul las instancias en ejecución de cada servicio.
# Binario estático sin dependencias externas: la imagen final es scratch (sin shell ni gestor de
# paquetes) y corre sin privilegios. El healthcheck es el mismo binario (-healthcheck).
FROM golang:1.22-alpine AS build
WORKDIR /src
COPY go.mod ./
COPY *.go ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/registrar .

FROM scratch
COPY --from=build /out/registrar /registrar
USER 65534:65534
EXPOSE 8090
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s CMD ["/registrar", "-healthcheck"]
ENTRYPOINT ["/registrar"]
