#include "net/mute_api.hpp"

#include <gtest/gtest.h>

#include "support/capture_log.hpp"
#include "support/fake_revocation.hpp"
#include "support/jwt.hpp"

using namespace voice::net;
using namespace voice::testing;

namespace {

class MuteApiTest : public ::testing::Test {
 protected:
  MuteDecision decide(std::string_view method, const std::string& target,
                      std::optional<std::string> authorization) {
    std::optional<std::string_view> auth;
    if (authorization) auth = *authorization;
    return decide_mute_request({method, target, auth}, verifier, revocation, kNow);
  }
  static std::string bearer(const nlohmann::json& claims) { return "Bearer " + sign_jwt(claims); }
  static constexpr const char* kPath = "/api/v1/voice/rooms/room-1/mutes/guest%3Aana";
  unsigned status(const MuteDecision& d) {
    auto* r = std::get_if<Reject>(&d);
    return r ? r->status : 0;
  }

  voice::auth::TokenVerifier verifier{kSecret, kIssuer, kAudience};
  FakeRevocation revocation;
};

}  // namespace

TEST(ParseMutePath, ExtractsRoomAndUser) {
  auto p = parse_mute_path("/api/v1/voice/rooms/room-1/mutes/guest%3Aana");
  ASSERT_TRUE(p);
  EXPECT_EQ(p->first, "room-1");
  EXPECT_EQ(p->second, "guest:ana");
  EXPECT_TRUE(parse_mute_path("/api/v1/voice/rooms/r/mutes/u?x=1")) << "ignora la query";
}

TEST(ParseMutePath, RejectsOtherPaths) {
  for (const char* t : {"/api/v1/voice/rooms/r/mutes/", "/api/v1/voice/rooms//mutes/u",
                        "/api/v1/voice/rooms/r/bans/u", "/api/v1/voice/rooms/r/mutes/u/extra",
                        "/api/v1/voice/rooms/r", "/healthz", "/api/v1/voice/rooms/r/mutes"})
    EXPECT_FALSE(parse_mute_path(t)) << t;
}

// HU-VOZ-04: el host silencia (PUT) y levanta el silencio (DELETE).
TEST_F(MuteApiTest, HostCanMuteAndUnmute) {
  auto put = decide("PUT", kPath, bearer(host_claims()));
  auto* cmd = std::get_if<MuteCommand>(&put);
  ASSERT_NE(cmd, nullptr);
  EXPECT_EQ(cmd->room_id, "room-1");
  EXPECT_EQ(cmd->user_id, "guest:ana");
  EXPECT_TRUE(cmd->muted);
  EXPECT_EQ(revocation.calls, 1) << "revisa la revocación del host";

  auto del = decide("DELETE", kPath, bearer(host_claims()));
  ASSERT_NE(std::get_if<MuteCommand>(&del), nullptr);
  EXPECT_FALSE(std::get<MuteCommand>(del).muted);
}

TEST_F(MuteApiTest, CohostCanMute) {
  auto c = host_claims();
  c["role"] = "cohost";
  EXPECT_TRUE(std::holds_alternative<MuteCommand>(decide("PUT", kPath, bearer(c))));
}

TEST_F(MuteApiTest, AcceptsLowercaseBearer) {
  EXPECT_TRUE(std::holds_alternative<MuteCommand>(decide("PUT", kPath, "bearer " + sign_jwt(host_claims()))));
}

// HU-VOZ-04 AC3: un no-host recibe 403.
TEST_F(MuteApiTest, ParticipantGets403) {
  EXPECT_EQ(status(decide("PUT", kPath, bearer(guest_claims()))), 403u);
  EXPECT_EQ(status(decide("DELETE", kPath, bearer(guest_claims()))), 403u);
}

TEST_F(MuteApiTest, HostOfAnotherRoomGets403) {
  EXPECT_EQ(status(decide("PUT", kPath, bearer(host_claims("room-2")))), 403u);
}

TEST_F(MuteApiTest, MissingOrBadTokenGets401) {
  EXPECT_EQ(status(decide("PUT", kPath, std::nullopt)), 401u);
  EXPECT_EQ(status(decide("PUT", kPath, "Basic abc")), 401u);
  EXPECT_EQ(status(decide("PUT", kPath, "Bearer ")), 401u);
  EXPECT_EQ(status(decide("PUT", kPath, "Bearer basura")), 401u);
  EXPECT_EQ(status(decide("PUT", kPath, "Bearer " + sign_jwt(host_claims(), "otro"))), 401u);
  auto expired = host_claims();
  expired["exp"] = kNow - 1;
  EXPECT_EQ(status(decide("PUT", kPath, bearer(expired))), 401u);
  EXPECT_EQ(revocation.calls, 0);
}

// ADR 0030 (AC1): un ticket de otro servicio no administra la voz.
TEST_F(MuteApiTest, TicketOfAnotherServiceGets401) {
  for (const char* aud : {"tint:sync", "tint:stream", "tint:analytics"}) {
    auto claims = host_claims();
    claims["aud"] = aud;
    EXPECT_EQ(status(decide("PUT", kPath, bearer(claims))), 401u) << aud;
    EXPECT_EQ(status(decide("PUT", "/api/v1/voice/rooms/room-1/stage/guest%3Aana", bearer(claims))), 401u)
        << aud;
  }
}

TEST_F(MuteApiTest, RevokedHostGets401AndRedisDownGets503) {
  revocation.revoke("jti-host");
  EXPECT_EQ(status(decide("PUT", kPath, bearer(host_claims()))), 401u);
  revocation.unavailable = true;
  EXPECT_EQ(status(decide("PUT", kPath, bearer(host_claims()))), 503u);
}

TEST_F(MuteApiTest, WrongMethodOrPath) {
  EXPECT_EQ(status(decide("GET", kPath, bearer(host_claims()))), 405u);
  EXPECT_EQ(status(decide("POST", kPath, bearer(host_claims()))), 405u);
  EXPECT_EQ(status(decide("PUT", "/api/v1/voice/rooms/room-1", bearer(host_claims()))), 404u);
}

// --- ADR 0019: escenario de las salas live ------------------------------------------------
//   PUT|DELETE /api/v1/voice/rooms/{room_id}/stage/{user_id} (SET room:{id}:voice:stage)
// Mismas reglas que los silencios. Un resultado que no es Reject es el comando para el
// servidor (que escribe el SET y responde 204).

namespace {
constexpr const char* kStagePath = "/api/v1/voice/rooms/room-1/stage/guest%3Aana";
}  // namespace

TEST_F(MuteApiTest, HostCanPutAndDeleteOnStage) {
  EXPECT_EQ(status(decide("PUT", kStagePath, bearer(host_claims()))), 0u) << "host invita al escenario";
  EXPECT_EQ(status(decide("DELETE", kStagePath, bearer(host_claims()))), 0u) << "host lo retira";
  EXPECT_EQ(revocation.calls, 2) << "revisa la revocación del host";
}

TEST_F(MuteApiTest, CohostCanManageTheStage) {
  auto c = host_claims();
  c["role"] = "cohost";
  EXPECT_EQ(status(decide("PUT", kStagePath, bearer(c))), 0u);
}

TEST_F(MuteApiTest, StageByParticipantOrOtherRoomGets403) {
  EXPECT_EQ(status(decide("PUT", kStagePath, bearer(guest_claims()))), 403u);
  EXPECT_EQ(status(decide("DELETE", kStagePath, bearer(guest_claims()))), 403u);
  EXPECT_EQ(status(decide("PUT", kStagePath, bearer(host_claims("room-2")))), 403u);
}

TEST_F(MuteApiTest, StageWithoutOrWithBadTokenGets401) {
  EXPECT_EQ(status(decide("PUT", kStagePath, std::nullopt)), 401u);
  EXPECT_EQ(status(decide("PUT", kStagePath, "Bearer basura")), 401u);
  auto expired = host_claims();
  expired["exp"] = kNow - 1;
  EXPECT_EQ(status(decide("PUT", kStagePath, bearer(expired))), 401u);
  revocation.revoke("jti-host");
  EXPECT_EQ(status(decide("PUT", kStagePath, bearer(host_claims()))), 401u);
}

TEST_F(MuteApiTest, StageFailsClosedWhenRevocationIsUnavailable) {
  revocation.unavailable = true;
  EXPECT_EQ(status(decide("PUT", kStagePath, bearer(host_claims()))), 503u);
}

TEST_F(MuteApiTest, StageWrongMethodGets405) {
  EXPECT_EQ(status(decide("GET", kStagePath, bearer(host_claims()))), 405u);
  EXPECT_EQ(status(decide("POST", kStagePath, bearer(host_claims()))), 405u);
}

TEST_F(MuteApiTest, StagePathMustBeWellFormed) {
  for (const char* t : {"/api/v1/voice/rooms/room-1/stage/", "/api/v1/voice/rooms//stage/u",
                        "/api/v1/voice/rooms/room-1/stage/u/extra"})
    EXPECT_EQ(status(decide("PUT", t, bearer(host_claims()))), 404u) << t;
}

TEST_F(MuteApiTest, StageCommandCarriesRoomUserAndAction) {
  auto put = decide("PUT", kStagePath, bearer(host_claims()));
  auto* add = std::get_if<StageCommand>(&put);
  ASSERT_NE(add, nullptr);
  EXPECT_EQ(add->room_id, "room-1");
  EXPECT_EQ(add->user_id, "guest:ana");
  EXPECT_TRUE(add->on_stage);
  auto del = decide("DELETE", kStagePath, bearer(host_claims()));
  ASSERT_NE(std::get_if<StageCommand>(&del), nullptr);
  EXPECT_FALSE(std::get<StageCommand>(del).on_stage);
  EXPECT_EQ(std::get_if<MuteCommand>(&put), nullptr) << "el escenario no es un silencio";
}

TEST(ParseStagePath, OnlyMatchesTheStageSegment) {
  auto p = parse_stage_path("/api/v1/voice/rooms/room-1/stage/guest%3Aana?x=1");
  ASSERT_TRUE(p);
  EXPECT_EQ(p->first, "room-1");
  EXPECT_EQ(p->second, "guest:ana");
  EXPECT_FALSE(parse_stage_path("/api/v1/voice/rooms/room-1/mutes/u"));
  EXPECT_FALSE(parse_mute_path("/api/v1/voice/rooms/room-1/stage/u"));
}

// dominio-transmision §6.1: errores de las rutas nuevas en UPPER_SNAKE.
TEST(RestErrorCode, MapsStatusToUpperSnake) {
  EXPECT_EQ(rest_error_code(401), "UNAUTHORIZED");
  EXPECT_EQ(rest_error_code(403), "FORBIDDEN");
  EXPECT_EQ(rest_error_code(404), "NOT_FOUND");
  EXPECT_EQ(rest_error_code(405), "METHOD_NOT_ALLOWED");
  EXPECT_EQ(rest_error_code(503), "UNAVAILABLE");
}

// Escenario 4: cada rechazo de autorización deja un warn con motivo, ruta y sala; nunca el token.
TEST_F(MuteApiTest, LogsRejectionsWithoutTheToken) {
  auto wrong_aud = host_claims();
  wrong_aud["aud"] = "tint:stream";
  auto participant = guest_claims();
  struct Case {
    std::optional<std::string> authorization;
    std::string reason;
  };
  for (const auto& c :
       {Case{std::nullopt, "bearer token required"}, Case{bearer(wrong_aud), "wrong audience"},
        Case{bearer(host_claims("room-2")), "token is for another room"},
        Case{bearer(participant), "only the host can moderate"}}) {
    CaptureLog log;
    decide("PUT", kPath, c.authorization);
    const std::string out = log.str();
    EXPECT_NE(out.find(R"("level":"warn")"), std::string::npos) << out;
    EXPECT_NE(out.find(R"("reason":")" + c.reason + "\""), std::string::npos) << out;
    EXPECT_NE(out.find(R"("route":"/api/v1/voice/rooms/{room_id}/mutes/{user_id}")"), std::string::npos)
        << out;
    EXPECT_NE(out.find(R"("method":"PUT")"), std::string::npos) << out;
    EXPECT_NE(out.find(R"("room_id":"room-1")"), std::string::npos) << out;
    if (c.authorization) {
      EXPECT_EQ(out.find(c.authorization->substr(7)), std::string::npos) << "nunca se registra el token";
    }
  }
}

TEST_F(MuteApiTest, LogsRevokedTokensOnTheStageRoute) {
  revocation.revoke("jti-host");
  CaptureLog log;
  decide("DELETE", "/api/v1/voice/rooms/room-1/stage/guest%3Aana", bearer(host_claims()));
  EXPECT_NE(log.str().find(R"("reason":"token revoked")"), std::string::npos) << log.str();
  EXPECT_NE(log.str().find(R"("route":"/api/v1/voice/rooms/{room_id}/stage/{user_id}")"), std::string::npos);
}

TEST_F(MuteApiTest, DoesNotLogAcceptedRequests) {
  CaptureLog log;
  decide("PUT", kPath, bearer(host_claims()));
  EXPECT_EQ(log.str(), "");
}
