#include "config.hpp"

#include <algorithm>
#include <array>
#include <cctype>
#include <charconv>

namespace voice {
namespace {

std::string trim(std::string_view s) {
  const auto begin = s.find_first_not_of(" \t\r\n");
  if (begin == std::string_view::npos) return {};
  const auto end = s.find_last_not_of(" \t\r\n");
  return std::string(s.substr(begin, end - begin + 1));
}

template <typename T>
std::optional<T> parse_number(std::string_view s) {
  T value{};
  auto [ptr, ec] = std::from_chars(s.data(), s.data() + s.size(), value);
  if (ec != std::errc{} || ptr != s.data() + s.size() || s.empty()) return std::nullopt;
  return value;
}

// Escenario 4: con un secreto vacío, corto o de ejemplo cualquiera puede firmar tickets.
// El motivo nunca incluye el valor.
std::optional<std::string> weak_secret_reason(const std::string& secret) {
  if (secret.empty()) return "JWT_SECRET es obligatoria";
  if (secret.size() < kMinJwtSecretBytes)
    return "JWT_SECRET debe tener al menos " + std::to_string(kMinJwtSecretBytes) + " bytes";
  std::string lower(secret);
  std::ranges::transform(lower, lower.begin(),
                         [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
  for (std::string_view placeholder :
       std::array<std::string_view, 3>{"change-in-prod", "change-me", "changeme"})
    if (lower.find(placeholder) != std::string::npos)
      return "JWT_SECRET es un valor de ejemplo: genera uno propio";
  return std::nullopt;
}

}  // namespace

std::vector<std::string> split_csv(std::string_view csv) {
  std::vector<std::string> out;
  while (!csv.empty()) {
    auto comma = csv.find(',');
    auto item = trim(csv.substr(0, comma));
    if (!item.empty()) out.push_back(std::move(item));
    if (comma == std::string_view::npos) break;
    csv.remove_prefix(comma + 1);
  }
  return out;
}

std::expected<Config, std::string> load_config(const EnvLookup& env) {
  Config cfg;
  auto get = [&](std::string_view key) { return env(key).value_or(""); };

  cfg.jwt_secret = trim(get("JWT_SECRET"));
  if (auto reason = weak_secret_reason(cfg.jwt_secret)) return std::unexpected(*reason);
  cfg.redis_url = get("REDIS_URL");
  if (cfg.redis_url.empty()) return std::unexpected("REDIS_URL es obligatoria (revocación: falla cerrado)");

  if (auto addr = get("VOICE_CORE_ADDR"); !addr.empty()) {
    auto colon = addr.rfind(':');
    if (colon == std::string::npos) return std::unexpected("VOICE_CORE_ADDR debe ser host:puerto");
    auto port = parse_number<std::uint16_t>(std::string_view(addr).substr(colon + 1));
    if (!port) return std::unexpected("VOICE_CORE_ADDR tiene un puerto inválido");
    cfg.port = *port;
    if (colon > 0) cfg.host = addr.substr(0, colon);
  }
  if (auto v = get("JWT_ISSUER"); !v.empty()) cfg.jwt_issuer = v;
  // Sin la variable vale la audiencia propia; definida pero en blanco es un error de despliegue.
  if (auto v = env("JWT_AUDIENCE")) {
    cfg.jwt_audience = trim(*v);
    if (cfg.jwt_audience.empty()) return std::unexpected("JWT_AUDIENCE está definida pero vacía");
  }
  cfg.jwt_legacy_audience = trim(get("JWT_LEGACY_AUDIENCE"));

  auto origins = get("ALLOWED_ORIGINS");
  cfg.allowed_origins = split_csv(origins.empty() ? "localhost:5173,127.0.0.1:5173" : origins);

  if (auto v = get("VOICE_MAX_MEMBERS"); !v.empty()) {
    auto max = parse_number<std::size_t>(v);
    if (!max || *max < 2 || *max > 16) return std::unexpected("VOICE_MAX_MEMBERS debe estar entre 2 y 16");
    cfg.max_members = *max;
  }

  cfg.stun_urls = split_csv(get("STUN_URLS"));
  cfg.turn_urls = split_csv(get("TURN_URLS"));
  cfg.turn_secret = get("TURN_SECRET");
  if (!cfg.turn_urls.empty() && cfg.turn_secret.empty())
    return std::unexpected("TURN_URLS necesita TURN_SECRET para firmar credenciales");
  if (auto v = get("TURN_TTL_SECONDS"); !v.empty()) {
    auto ttl = parse_number<std::int64_t>(v);
    if (!ttl || *ttl <= 0) return std::unexpected("TURN_TTL_SECONDS debe ser positivo");
    cfg.turn_ttl_s = *ttl;
  }
  return cfg;
}

}  // namespace voice
