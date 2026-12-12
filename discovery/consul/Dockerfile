# Registro de servicios de TINT (ADR 0036): Consul oficial con la configuración del servidor y la
# inicialización de sus ACL dentro de la imagen, sin montajes (no dependen de la ruta del checkout
# ni de las etiquetas de SELinux). El mismo build sirve a `consul` y a `consul-init`.
FROM hashicorp/consul:2.1.1
COPY server.hcl /consul/config/server.hcl
COPY --chmod=0755 acl-init.sh /usr/local/bin/consul-acl-init
