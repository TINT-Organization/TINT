# Servidor de Consul de TINT (ADR 0036, R2 Service Discovery): registro de servicios con chequeos
# de salud. Un solo servidor: el registro es una dependencia blanda (el gateway conserva la última
# lista sana y, sin ella, vuelve al DNS de Docker), así que no hace falta un quórum de tres.
node_name            = "tint-consul"
datacenter           = "tint"
server               = true
bootstrap_expect     = 1
client_addr          = "0.0.0.0"
disable_update_check = true
log_json             = true

# Elección de líder rápida: el valor por defecto (5) es para máquinas lentas.
performance {
  raft_multiplier = 1
}

ui_config {
  enabled = true
}

# Solo descubrimiento: sin service mesh (Connect) ni su autoridad de certificados.
connect {
  enabled = false
}

# Solo la API HTTP (8500): el gateway y el registrador hablan HTTP; sin DNS ni gRPC.
ports {
  dns      = -1
  grpc_tls = -1
}

# Denegar por defecto: sin token no se lee ni se escribe el registro. Los tokens de gestión y del
# agente llegan por CONSUL_LOCAL_CONFIG desde .env (ADR 0022); consul-init crea los demás.
acl {
  enabled        = true
  default_policy = "deny"
  down_policy    = "extend-cache"
}
