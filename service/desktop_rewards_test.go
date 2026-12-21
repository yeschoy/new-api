package service

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/QuantumNous/new-api/common"
	"github.com/QuantumNous/new-api/model"
	"github.com/QuantumNous/new-api/setting"
	"github.com/QuantumNous/new-api/setting/config"
	"github.com/QuantumNous/new-api/setting/operation_setting"
	"github.com/glebarez/sqlite"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
	"gorm.io/driver/mysql"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

// setupDesktopRewardsTest 建内存库并迁移桌面奖励所需全部表；返回库和基础用户。
func setupDesktopRewardsTest(t *testing.T) (*gorm.DB, *model.User) {
	t.Helper()
	previousDB, previousLogDB := model.DB, model.LOG_DB
	previousRedis := common.RedisEnabled
	db, err := gorm.Open(sqlite.Open(":memory:"), &gorm.Config{})
	require.NoError(t, err)
	sqlDB, err := db.DB()
	require.NoError(t, err)
	sqlDB.SetMaxOpenConns(1)
	require.NoError(t, db.AutoMigrate(
		&model.User{}, &model.UserSession{}, &model.AuthFlow{}, &model.UserAccessToken{},
		&model.Token{}, &model.Log{}, &model.WalletRefundCreditEvent{}, &model.Option{},
		&model.DesktopIssuedKey{}, &model.DesktopRewardClaim{}, &model.DesktopRewardIdentityUse{}, &model.DesktopRewardBudget{},
	))
	model.DB = db
	model.LOG_DB = db
	common.RedisEnabled = false
	t.Cleanup(func() {
		model.DB = previousDB
		model.LOG_DB = previousLogDB
		common.RedisEnabled = previousRedis
		_ = sqlDB.Close()
	})
	user := &model.User{
		Username: "desktop-rewards-user", Password: "unused", Role: common.RoleCommonUser,
		Status: common.UserStatusEnabled, Group: "default", AuthVersion: 1, Email: "user@example.com",
	}
	require.NoError(t, db.Create(user).Error)
	return db, user
}

// useDesktopRewardsSetting 快照并改写桌面奖励配置，测试结束恢复。
func useDesktopRewardsSetting(t *testing.T, values map[string]string) {
	t.Helper()
	saved := config.GlobalConfig.ExportAllConfigs()
	t.Cleanup(func() {
		require.NoError(t, config.GlobalConfig.LoadFromDB(saved))
	})
	require.NoError(t, config.GlobalConfig.UpdateFromMap("desktop_rewards_setting", values))
}

func useDesktopRewardsPrice(t *testing.T, price float64) {
	t.Helper()
	previous := operation_setting.Price
	operation_setting.Price = price
	t.Cleanup(func() { operation_setting.Price = previous })
}

func desktopRewardsErrorCode(t *testing.T, err error) string {
	t.Helper()
	var flowErr *DesktopRewardError
	require.ErrorAs(t, err, &flowErr)
	return flowErr.Code
}

func desktopRewardIdentity(userID int, sessionID string) AuthIdentity {
	return AuthIdentity{UserID: userID, SessionID: sessionID}
}

// clientDesktopRewardAttestationHeader 在测试里扮演官方客户端：按约定的消息
// 格式对 nonce 签名，拼出请求头。
func clientDesktopRewardAttestationHeader(secretHex string, keyId int, nonce string, identity AuthIdentity, timestamp int64, purpose string) string {
	secret, _ := hex.DecodeString(secretHex)
	message := strings.Join([]string{
		"desktop-reward-attest-v1",
		nonce,
		identity.SessionID,
		strconv.Itoa(identity.UserID),
		strconv.FormatInt(timestamp, 10),
		purpose,
	}, "\n")
	mac := hmac.New(sha256.New, secret)
	_, _ = mac.Write([]byte(message))
	return fmt.Sprintf("v1 k=%d t=%d n=%s s=%s", keyId, timestamp, nonce, hex.EncodeToString(mac.Sum(nil)))
}

func enableDesktopRewardsCampaign(t *testing.T) {
	useDesktopRewardsSetting(t, map[string]string{
		"enabled":                  "true",
		"first_connect_amount_cny": "1",
		"first_call_amount_cny":    "2",
		"call_threshold_tokens":    "2000",
		"call_window_hours":        "72",
	})
}

func TestDesktopTokenLooksClientMintedShape(t *testing.T) {
	emptyIps := ""
	allowIps := "1.2.3.4"
	clientToken := func(mutate func(token *model.Token)) *model.Token {
		token := &model.Token{
			Name:               "野菜API Codex-e8039bc0-1a2b3c4d5e6f7a8b",
			UnlimitedQuota:     true,
			ExpiredTime:        -1,
			ModelLimitsEnabled: true,
			CrossGroupRetry:    false,
			Group:              "default",
			AllowIps:           &emptyIps,
		}
		if mutate != nil {
			mutate(token)
		}
		return token
	}
	assert.True(t, DesktopTokenLooksClientMinted("YesChoyDesktop/0.5.16", clientToken(nil)), "current client shape must pass")
	assert.True(t, DesktopTokenLooksClientMinted("YesChoyDesktop/0.4.20", clientToken(func(token *model.Token) {
		token.Name = "野菜API cx-e8039bc07a1b2c3d"
	})), "legacy client name must pass")
	assert.False(t, DesktopTokenLooksClientMinted("Mozilla/5.0", clientToken(nil)), "browser user agent must be rejected")
	assert.False(t, DesktopTokenLooksClientMinted("YesChoyDesktop/0.5.16", clientToken(func(token *model.Token) {
		token.Name = "my own key"
	})), "non client name must be rejected")
	assert.False(t, DesktopTokenLooksClientMinted("YesChoyDesktop/0.5.16", clientToken(func(token *model.Token) {
		token.UnlimitedQuota = false
	})), "non unlimited quota must be rejected")
	assert.False(t, DesktopTokenLooksClientMinted("YesChoyDesktop/0.5.16", clientToken(func(token *model.Token) {
		token.ModelLimitsEnabled = false
	})), "model limits must stay enabled")
	assert.False(t, DesktopTokenLooksClientMinted("YesChoyDesktop/0.5.16", clientToken(func(token *model.Token) {
		token.CrossGroupRetry = true
	})), "cross group retry must stay disabled")
	assert.False(t, DesktopTokenLooksClientMinted("YesChoyDesktop/0.5.16", clientToken(func(token *model.Token) {
		token.AllowIps = &allowIps
	})), "ip allow list must be empty")
	assert.False(t, DesktopTokenLooksClientMinted("YesChoyDesktop/0.5.16", clientToken(func(token *model.Token) {
		token.Group = "auto"
	})), "auto group is not the client shape")
}

func TestRegisterDesktopIssuedKeyFromTokenRequiresShapeAndAttestation(t *testing.T) {
	db, user := setupDesktopRewardsTest(t)
	identity := desktopRewardIdentity(user.Id, "desktop-session")
	clientToken := &model.Token{
		Id: 0, Name: "野菜API Codex-e8039bc0-1a2b3c4d5e6f7a8b",
		UnlimitedQuota: true, ExpiredTime: -1, ModelLimitsEnabled: true,
		Group: "default",
	}

	// 没有形状（UA 不对）不登记。
	require.NoError(t, RegisterDesktopIssuedKeyFromToken(identity, "curl/8.0", clientToken, "", time.Now().Unix()))
	count := int64(0)
	require.NoError(t, db.Model(&model.DesktopIssuedKey{}).Count(&count).Error)
	assert.Zero(t, count)

	// 形状通过且未开启挑战签名：登记为未验证。
	enableDesktopRewardsCampaign(t)
	require.NoError(t, db.Create(&model.Token{Id: 11, UserId: user.Id, Name: clientToken.Name, Key: "sk-test-1", Group: "default"}).Error)
	minted := *clientToken
	minted.Id = 11
	require.NoError(t, RegisterDesktopIssuedKeyFromToken(identity, "YesChoyDesktop/0.5.16", &minted, "", time.Now().Unix()))
	var issued model.DesktopIssuedKey
	require.NoError(t, db.Where("token_id = ?", 11).First(&issued).Error)
	assert.Equal(t, user.Id, issued.UserId)
	assert.Equal(t, "desktop-session", issued.SessionId)
	assert.False(t, issued.Attested)

	// 同一枚密钥重复登记幂等，保留首行。
	require.NoError(t, RegisterDesktopIssuedKeyFromToken(identity, "YesChoyDesktop/0.5.16", &minted, "", time.Now().Unix()))
	require.NoError(t, db.Model(&model.DesktopIssuedKey{}).Count(&count).Error)
	assert.Equal(t, int64(1), count)

	// 开启挑战签名后，无签名头的建 Key 不登记。
	useDesktopRewardsSetting(t, map[string]string{
		"enabled": "true", "require_attestation": "true",
		"attestation_keys": `[{"id":7,"secret":"0123456789abcdef0123456789abcdef"}]`,
	})
	require.NoError(t, db.Create(&model.Token{Id: 12, UserId: user.Id, Name: clientToken.Name, Key: "sk-test-2", Group: "default"}).Error)
	minted2 := *clientToken
	minted2.Id = 12
	require.Error(t, RegisterDesktopIssuedKeyFromToken(identity, "YesChoyDesktop/0.5.16", &minted2, "", time.Now().Unix()))
	var missing int64
	require.NoError(t, db.Model(&model.DesktopIssuedKey{}).Where("token_id = ?", 12).Count(&missing).Error)
	assert.Zero(t, missing)
}

func TestDesktopRewardAttestationIssueVerifyAndReplay(t *testing.T) {
	_, user := setupDesktopRewardsTest(t)
	identity := desktopRewardIdentity(user.Id, "desktop-session")
	secretHex := "0123456789abcdef0123456789abcdef"
	useDesktopRewardsSetting(t, map[string]string{
		"enabled":          "true",
		"attestation_keys": `[{"id":7,"secret":"` + secretHex + `"}]`,
	})
	useDesktopAuthorizationRedis(t)

	view, err := IssueDesktopRewardAttestation(identity)
	require.NoError(t, err)
	assert.Equal(t, 7, view.KeyId)
	assert.NotEmpty(t, view.Nonce)

	now := time.Now().Unix()
	header := clientDesktopRewardAttestationHeader(secretHex, 7, view.Nonce, identity, now, DesktopRewardAttestationPurposeCreateKey)
	require.NoError(t, ConsumeDesktopRewardAttestation(header, identity, DesktopRewardAttestationPurposeCreateKey))

	// nonce 已被消费：重放同一头失败。
	assert.Equal(t, "reward_attestation_invalid", desktopRewardsErrorCode(t, ConsumeDesktopRewardAttestation(header, identity, DesktopRewardAttestationPurposeCreateKey)))

	// 用途不符：HMAC 对不上（nonce 未烧掉），换正确用途仍可成功。
	view, err = IssueDesktopRewardAttestation(identity)
	require.NoError(t, err)
	wrongPurpose := clientDesktopRewardAttestationHeader(secretHex, 7, view.Nonce, identity, now, DesktopRewardClaimPurpose("first_connect"))
	assert.Equal(t, "reward_attestation_invalid", desktopRewardsErrorCode(t, ConsumeDesktopRewardAttestation(wrongPurpose, identity, DesktopRewardAttestationPurposeCreateKey)))
	rightPurpose := clientDesktopRewardAttestationHeader(secretHex, 7, view.Nonce, identity, now, DesktopRewardAttestationPurposeCreateKey)
	require.NoError(t, ConsumeDesktopRewardAttestation(rightPurpose, identity, DesktopRewardAttestationPurposeCreateKey))

	// 会话不同不能复用：nonce 绑定签发它的桌面会话。
	view, err = IssueDesktopRewardAttestation(identity)
	require.NoError(t, err)
	otherIdentity := desktopRewardIdentity(user.Id, "another-session")
	foreignHeader := clientDesktopRewardAttestationHeader(secretHex, 7, view.Nonce, otherIdentity, now, DesktopRewardAttestationPurposeCreateKey)
	assert.Equal(t, "reward_attestation_invalid", desktopRewardsErrorCode(t, ConsumeDesktopRewardAttestation(foreignHeader, identity, DesktopRewardAttestationPurposeCreateKey)))

	// 时间偏移过大拒绝。
	view, err = IssueDesktopRewardAttestation(identity)
	require.NoError(t, err)
	stale := clientDesktopRewardAttestationHeader(secretHex, 7, view.Nonce, identity, now-3600, DesktopRewardAttestationPurposeCreateKey)
	assert.Equal(t, "reward_attestation_invalid", desktopRewardsErrorCode(t, ConsumeDesktopRewardAttestation(stale, identity, DesktopRewardAttestationPurposeCreateKey)))

	// 未知密钥 id 拒绝；头部缺失拒绝。
	view, err = IssueDesktopRewardAttestation(identity)
	require.NoError(t, err)
	unknownKey := clientDesktopRewardAttestationHeader(secretHex, 8, view.Nonce, identity, now, DesktopRewardAttestationPurposeCreateKey)
	assert.Equal(t, "reward_attestation_invalid", desktopRewardsErrorCode(t, ConsumeDesktopRewardAttestation(unknownKey, identity, DesktopRewardAttestationPurposeCreateKey)))
	assert.Equal(t, "reward_attestation_invalid", desktopRewardsErrorCode(t, ConsumeDesktopRewardAttestation("", identity, DesktopRewardAttestationPurposeCreateKey)))

	// 未配置密钥时签发直接拒绝（UpdateFromMap 不会删除字段，显式置空）。
	useDesktopRewardsSetting(t, map[string]string{"enabled": "true", "attestation_keys": "[]"})
	_, err = IssueDesktopRewardAttestation(identity)
	assert.Equal(t, "reward_attestation_not_configured", desktopRewardsErrorCode(t, err))
}

func TestDesktopRewardQualifyingCallThreshold(t *testing.T) {
	db, user := setupDesktopRewardsTest(t)
	now := time.Now().Unix()
	require.NoError(t, model.RegisterDesktopIssuedKey(101, user.Id, "s1", false, now))
	require.NoError(t, db.Create(&model.Token{Id: 101, UserId: user.Id, Key: "k1", Name: "t1", Group: "default"}).Error)

	insertLog := func(id int, tokenId int, createdAt int64, prompt int, completion int, quota int, other string) {
		require.NoError(t, db.Create(&model.Log{
			Id: id, UserId: user.Id, CreatedAt: createdAt, Type: model.LogTypeConsume,
			TokenName: "t", TokenId: tokenId, PromptTokens: prompt, CompletionTokens: completion, Quota: quota, Other: other,
		}).Error)
	}

	// 窗口外的大请求不算。
	insertLog(1, 101, now-73*3600, 9000, 100, 50000, "")
	// 同用户其他密钥的请求不算。
	require.NoError(t, db.Create(&model.Token{Id: 102, UserId: user.Id, Key: "k2", Name: "t2", Group: "default"}).Error)
	insertLog(2, 102, now-60, 9000, 100, 50000, "")
	// 错误日志不算。
	require.NoError(t, db.Create(&model.Log{Id: 3, UserId: user.Id, CreatedAt: now - 60, Type: model.LogTypeError, TokenId: 101, PromptTokens: 9000, CompletionTokens: 100, Quota: 50000}).Error)
	// 窗口内不足门槛的小请求不算。
	insertLog(4, 101, now-60, 100, 100, 500, `{"cache_tokens":50}`)
	// probe 级别的请求也不算。
	insertLog(5, 101, now-50, 64, 16, 100, "")
	// 免费（quota=0）的大请求在开启最低扣费门槛时不算。
	insertLog(6, 101, now-45, 3000, 500, 0, "")

	ids, err := model.DesktopIssuedKeyTokenIds(user.Id, false)
	require.NoError(t, err)
	qualified, err := model.UserHasQualifyingDesktopCall(ids, now-72*3600, 2000, 10000)
	require.NoError(t, err)
	assert.False(t, qualified, "free or under-threshold calls must not qualify when minCostQuota > 0")

	// 缓存 token 计入且有扣费，但窗口累计扣费仍低于门槛时不算。
	insertLog(7, 101, now-40, 300, 200, 4000, `{"cache_tokens":1200,"cache_write_tokens":400}`)
	qualified, err = model.UserHasQualifyingDesktopCall(ids, now-72*3600, 2000, 10000)
	require.NoError(t, err)
	assert.False(t, qualified, "spend below minCostQuota must not qualify")

	// 不设扣费门槛时单条缓存过线即成立。
	qualified, err = model.UserHasQualifyingDesktopCall(ids, now-72*3600, 2000, 0)
	require.NoError(t, err)
	assert.True(t, qualified, "cache tokens must push the total over the threshold")

	// 窗口累计扣费补足到门槛后通过。
	insertLog(8, 101, now-30, 500, 300, 6000, "")
	qualified, err = model.UserHasQualifyingDesktopCall(ids, now-72*3600, 2000, 10000)
	require.NoError(t, err)
	assert.True(t, qualified, "paid token call plus cumulative window spend meeting minCostQuota must qualify")
}

func TestClaimDesktopRewardFullFlow(t *testing.T) {
	db, user := setupDesktopRewardsTest(t)
	useDesktopRewardsPrice(t, 7)
	enableDesktopRewardsCampaign(t)
	now := time.Now()

	// 活动未配置密钥使用、用户没有已绑身份：first_connect 锁定。
	bareUser := &model.User{Username: "bare", Password: "x", AffCode: "bare", Role: common.RoleCommonUser, Status: common.UserStatusEnabled, Group: "default", AuthVersion: 1}
	require.NoError(t, db.Create(bareUser).Error)
	view, err := DesktopRewardOverview(bareUser.Id, now)
	require.NoError(t, err)
	require.Len(t, view.Rewards, 2)
	assert.Equal(t, DesktopRewardStatusLocked, view.Rewards[0].Status)
	assert.Contains(t, view.Rewards[0].LockedReasons, desktopRewardLockedReasonIdentity)

	_, err = ClaimDesktopRewardForStage(setting.DesktopRewardStageFirstConnect, desktopRewardIdentity(bareUser.Id, "s"), "198.51.100.1", now)
	assert.Equal(t, "reward_identity_required", desktopRewardsErrorCode(t, err))

	// 未知档位。
	_, err = ClaimDesktopRewardForStage("third_call", desktopRewardIdentity(user.Id, "s"), "198.51.100.1", now)
	assert.Equal(t, "reward_unknown", desktopRewardsErrorCode(t, err))

	// 没有桌面密钥：不可领取。
	_, err = ClaimDesktopRewardForStage(setting.DesktopRewardStageFirstConnect, desktopRewardIdentity(user.Id, "s"), "198.51.100.1", now)
	assert.Equal(t, "reward_not_claimable", desktopRewardsErrorCode(t, err))

	// 登记密钥后 first_connect 可领取，入账金额正确。
	require.NoError(t, model.RegisterDesktopIssuedKey(201, user.Id, "s1", true, now.Unix()))
	before := user.Quota
	view, err = DesktopRewardOverview(user.Id, now)
	require.NoError(t, err)
	assert.Equal(t, DesktopRewardStatusClaimable, view.Rewards[0].Status)
	assert.Equal(t, DesktopRewardStatusLocked, view.Rewards[1].Status)
	assert.Contains(t, view.Rewards[1].LockedReasons, desktopRewardLockedReasonCall)

	claim, err := ClaimDesktopRewardForStage(setting.DesktopRewardStageFirstConnect, desktopRewardIdentity(user.Id, "s"), "198.51.100.1", now)
	require.NoError(t, err)
	assert.Equal(t, setting.DesktopRewardStageFirstConnect, claim.Id)
	assert.Equal(t, DesktopRewardStatusClaimed, claim.Status)
	assert.InDelta(t, 1.0, claim.AmountCny, 0.001)
	expectedQuota, err := model.DesktopRewardQuotaForCny(1)
	require.NoError(t, err)
	assert.Equal(t, expectedQuota, claim.QuotaCredited)

	var stored model.User
	require.NoError(t, db.Select("id", "quota").Where("id = ?", user.Id).First(&stored).Error)
	assert.Equal(t, before+expectedQuota, stored.Quota)
	assert.Equal(t, stored.Quota, claim.Quota)
	var events int64
	require.NoError(t, db.Model(&model.WalletRefundCreditEvent{}).Where("user_id = ? AND source_type = ?", user.Id, "desktop_reward").Count(&events).Error)
	assert.Equal(t, int64(1), events)

	// 同一用户重复领取被拒。
	_, err = ClaimDesktopRewardForStage(setting.DesktopRewardStageFirstConnect, desktopRewardIdentity(user.Id, "s"), "198.51.100.1", now)
	assert.Equal(t, "reward_not_claimable", desktopRewardsErrorCode(t, err))

	// 同一身份换账号（含 +alias 大小写变体）领取被拒。
	twin := &model.User{Username: "twin", Password: "x", AffCode: "twin", Role: common.RoleCommonUser, Status: common.UserStatusEnabled, Group: "default", AuthVersion: 1, Email: "USER+promo@example.com"}
	require.NoError(t, db.Create(twin).Error)
	require.NoError(t, model.RegisterDesktopIssuedKey(202, twin.Id, "s2", true, now.Unix()))
	_, err = ClaimDesktopRewardForStage(setting.DesktopRewardStageFirstConnect, desktopRewardIdentity(twin.Id, "s"), "198.51.100.2", now)
	assert.Equal(t, "reward_identity_taken", desktopRewardsErrorCode(t, err))

	// first_call：门槛内产生一条有真实扣费（>= 0.2 元）的过线请求后可领取。
	minCostQuota, err := model.DesktopRewardQuotaForCny(0.2)
	require.NoError(t, err)
	require.NoError(t, db.Create(&model.Log{
		UserId: user.Id, CreatedAt: now.Unix(), Type: model.LogTypeConsume,
		TokenName: "t", TokenId: 201, PromptTokens: 2500, CompletionTokens: 10, Quota: minCostQuota,
	}).Error)
	claim, err = ClaimDesktopRewardForStage(setting.DesktopRewardStageFirstCall, desktopRewardIdentity(user.Id, "s"), "198.51.100.1", now)
	require.NoError(t, err)
	expectedCallQuota, err := model.DesktopRewardQuotaForCny(2)
	require.NoError(t, err)
	assert.Equal(t, expectedCallQuota, claim.QuotaCredited)

	// 全部领完后概览显示 claimed。
	view, err = DesktopRewardOverview(user.Id, now)
	require.NoError(t, err)
	require.Len(t, view.Rewards, 2)
	assert.Equal(t, DesktopRewardStatusClaimed, view.Rewards[0].Status)
	assert.Equal(t, DesktopRewardStatusClaimed, view.Rewards[1].Status)

	// 活动关闭后概览返回空列表，领取按已结束拒绝。
	useDesktopRewardsSetting(t, map[string]string{"enabled": "false"})
	view, err = DesktopRewardOverview(user.Id, now)
	require.NoError(t, err)
	assert.Empty(t, view.Rewards)
	_, err = ClaimDesktopRewardForStage(setting.DesktopRewardStageFirstCall, desktopRewardIdentity(user.Id, "s"), "198.51.100.1", now)
	assert.Equal(t, "reward_campaign_ended", desktopRewardsErrorCode(t, err))
}

func TestDesktopRewardClaimDoubleSubmitKeepsSingleRow(t *testing.T) {
	db, user := setupDesktopRewardsTest(t)
	enableDesktopRewardsCampaign(t)
	now := time.Now().Unix()
	hashes := model.DesktopRewardIdentityHashes(&model.User{Email: "race@example.com"}, []string{"email"})
	require.Len(t, hashes, 1)

	guard := model.DesktopRewardClaimGuard{ClientIP: "198.51.100.9"}
	claim, newQuota, err := model.ClaimDesktopReward(setting.DesktopRewardCampaign, setting.DesktopRewardStageFirstConnect, user.Id, hashes, 5000, now, guard)
	require.NoError(t, err)
	assert.Positive(t, claim.Id)
	assert.Equal(t, 5000, newQuota)

	_, _, err = model.ClaimDesktopReward(setting.DesktopRewardCampaign, setting.DesktopRewardStageFirstConnect, user.Id, hashes, 5000, now, guard)
	assert.ErrorIs(t, err, model.ErrDesktopRewardAlreadyClaimed)

	var claims int64
	require.NoError(t, db.Model(&model.DesktopRewardClaim{}).Where("user_id = ?", user.Id).Count(&claims).Error)
	assert.Equal(t, int64(1), claims)
	var uses int64
	require.NoError(t, db.Model(&model.DesktopRewardIdentityUse{}).Count(&uses).Error)
	assert.Equal(t, int64(1), uses)
}

func TestDesktopRewardSettingValidationAndSanitization(t *testing.T) {
	// 保存校验：坏值拒绝，好值放行。
	invalid := []struct{ key, value string }{
		{"desktop_rewards_setting.enabled", "yes"},
		{"desktop_rewards_setting.first_connect_amount_cny", "-1"},
		{"desktop_rewards_setting.first_call_amount_cny", "101"},
		{"desktop_rewards_setting.first_call_min_cost_cny", "-0.1"},
		{"desktop_rewards_setting.first_call_min_cost_cny", "101"},
		{"desktop_rewards_setting.total_budget_cny", "-1"},
		{"desktop_rewards_setting.total_budget_cny", "1000001"},
		{"desktop_rewards_setting.daily_budget_cny", "-1"},
		{"desktop_rewards_setting.max_claims_per_ip_daily", "-1"},
		{"desktop_rewards_setting.max_claims_per_ip_daily", "1001"},
		{"desktop_rewards_setting.identity_providers", `["email","phone"]`},
		{"desktop_rewards_setting.attestation_keys", `[{"id":0,"secret":"0123456789abcdef"}]`},
		{"desktop_rewards_setting.attestation_keys", `[{"id":1,"secret":"zz"}]`},
		{"desktop_rewards_setting.attestation_keys", `[{"id":1,"secret":"0123456789abcdef"}]`},
		{"desktop_rewards_setting.campaign_ends_at", "-5"},
		{"desktop_rewards_setting.call_threshold_tokens", "0"},
		{"desktop_rewards_setting.call_window_hours", "1000"},
		{"desktop_rewards_setting.nope", "1"},
	}
	for _, item := range invalid {
		assert.Error(t, setting.ValidateDesktopRewardsOption(item.key, item.value), "key %s with %q must be rejected", item.key, item.value)
	}
	valid := []struct{ key, value string }{
		{"desktop_rewards_setting.enabled", "true"},
		{"desktop_rewards_setting.first_connect_amount_cny", "1.5"},
		{"desktop_rewards_setting.first_call_min_cost_cny", "0.2"},
		{"desktop_rewards_setting.total_budget_cny", "500"},
		{"desktop_rewards_setting.daily_budget_cny", "100"},
		{"desktop_rewards_setting.max_claims_per_ip_daily", "3"},
		{"desktop_rewards_setting.identity_providers", `["email","github"]`},
		{"desktop_rewards_setting.attestation_keys", `[{"id":1,"secret":"0123456789abcdef0123456789abcdef"}]`},
		{"desktop_rewards_setting.campaign_ends_at", "0"},
		{"desktop_rewards_setting.call_threshold_tokens", "2000"},
		{"desktop_rewards_setting.call_window_hours", "72"},
		{"something_else", "1"},
	}
	for _, item := range valid {
		assert.NoError(t, setting.ValidateDesktopRewardsOption(item.key, item.value), "key %s with %q must pass", item.key, item.value)
	}

	// 使用端兜底：坏配置归位。
	useDesktopRewardsSetting(t, map[string]string{
		"first_connect_amount_cny": "-3",
		"call_threshold_tokens":    "-2",
		"call_window_hours":        "0",
		"identity_providers":       `["email","email","phone"]`,
		"attestation_keys":         `[{"id":1,"secret":"short"},{"id":2,"secret":"0123456789abcdef0123456789abcdef"}]`,
	})
	snapshot := setting.SanitizedDesktopRewardsSetting()
	assert.Zero(t, snapshot.FirstConnectAmountCny, "negative amount disables the stage")
	assert.Equal(t, 1, snapshot.CallThresholdTokens)
	assert.Equal(t, 1, snapshot.CallWindowHours)
	assert.Equal(t, []string{"email"}, snapshot.IdentityProviders)
	require.Len(t, snapshot.AttestationKeys, 1)
	assert.Equal(t, 2, snapshot.AttestationKeys[0].Id)
	assert.Equal(t, "0123456789abcdef0123456789abcdef", setting.DesktopRewardAttestationSecretHex(snapshot, 2))
	assert.Empty(t, setting.DesktopRewardAttestationSecretHex(snapshot, 1))
}

// TestDesktopRewardTablesMigrateOnAllDialects 在真实数据库上验证三张新表
// AutoMigrate 幂等、唯一索引生效。环境变量未配置的方言自动跳过，CI 与本
// 地默认只跑 sqlite 分支；PostgreSQL/MySQL 验收时显式提供 DSN。
func TestDesktopRewardTablesMigrateOnAllDialects(t *testing.T) {
	for _, dialect := range []string{"sqlite", "mysql", "postgres"} {
		t.Run(dialect, func(t *testing.T) {
			var driver gorm.Dialector
			switch dialect {
			case "sqlite":
				driver = sqlite.Open(":memory:")
			case "mysql":
				dsn := os.Getenv("TEST_MYSQL_DSN")
				if dsn == "" {
					t.Skip("TEST_MYSQL_DSN is not configured")
				}
				driver = mysql.Open(dsn)
			case "postgres":
				dsn := os.Getenv("TEST_POSTGRES_DSN")
				if dsn == "" {
					t.Skip("TEST_POSTGRES_DSN is not configured")
				}
				driver = postgres.Open(dsn)
			}
			db, err := gorm.Open(driver, &gorm.Config{})
			require.NoError(t, err)
			sqlDB, err := db.DB()
			require.NoError(t, err)
			sqlDB.SetMaxOpenConns(1)
			defer func() { _ = sqlDB.Close() }()

			dropTables := func() {
				require.NoError(t, db.Migrator().DropTable("desktop_reward_budgets", "desktop_reward_identity_uses", "desktop_reward_claims", "desktop_issued_keys"))
			}
			if dialect != "sqlite" {
				// 共享实例上不留痕迹。
				defer dropTables()
			}

			for _, mode := range []string{"fresh", "upgrade_from_legacy"} {
				t.Run(mode, func(t *testing.T) {
					dropTables()
					now := time.Now().Unix()
					expectedLegacyCount := int64(0)
					expectedLegacySpent := int64(0)

					if mode == "upgrade_from_legacy" {
						// 模拟从 PR #56 旧表结构（无 client_ip 列、无 desktop_reward_budgets 表）原地升级，并预置历史记录。
						type legacyDesktopRewardClaim struct {
							Id        int    `gorm:"primaryKey;autoIncrement"`
							Campaign  string `gorm:"type:varchar(32);not null;uniqueIndex:ux_desktop_reward_claim_user,priority:1"`
							Stage     string `gorm:"type:varchar(32);not null;uniqueIndex:ux_desktop_reward_claim_user,priority:2"`
							UserId    int    `gorm:"not null;uniqueIndex:ux_desktop_reward_claim_user,priority:3"`
							Quota     int    `gorm:"not null"`
							CreatedAt int64  `gorm:"type:bigint;not null"`
						}
						require.NoError(t, db.Table("desktop_reward_claims").AutoMigrate(&legacyDesktopRewardClaim{}))
						require.NoError(t, db.Table("desktop_reward_claims").Create(&legacyDesktopRewardClaim{
							Campaign: "desktop_trial_v1", Stage: "first_connect", UserId: 500, Quota: 300, CreatedAt: now - 10,
						}).Error)
						expectedLegacyCount = 1
						expectedLegacySpent = 300
					}

					// 迁移两次，证明新库建表与旧库升级都幂等且保留历史数据。
					for range 2 {
						require.NoError(t, db.AutoMigrate(&model.DesktopIssuedKey{}, &model.DesktopRewardClaim{}, &model.DesktopRewardIdentityUse{}, &model.DesktopRewardBudget{}))
					}

					if mode == "upgrade_from_legacy" {
						var legacy model.DesktopRewardClaim
						require.NoError(t, db.Where("campaign = ? AND stage = ? AND user_id = ?", "desktop_trial_v1", "first_connect", 500).First(&legacy).Error)
						assert.Equal(t, 300, legacy.Quota)
						assert.Equal(t, "", legacy.ClientIp)
					}

					claim := &model.DesktopRewardClaim{Campaign: "desktop_trial_v1", Stage: "first_connect", UserId: 501, ClientIp: "203.0.113.10", Quota: 500, CreatedAt: now}
					require.NoError(t, db.Create(claim).Error)
					duplicate := &model.DesktopRewardClaim{Campaign: "desktop_trial_v1", Stage: "first_connect", UserId: 501, ClientIp: "203.0.113.10", Quota: 500, CreatedAt: now}
					require.Error(t, db.Create(duplicate).Error, "the (campaign, stage, user) unique index must hold on "+dialect)
					use := &model.DesktopRewardIdentityUse{Campaign: "desktop_trial_v1", Stage: "first_connect", IdentityHash: strings.Repeat("a", 64), ClaimId: claim.Id, CreatedAt: now}
					require.NoError(t, db.Create(use).Error)
					duplicateUse := &model.DesktopRewardIdentityUse{Campaign: "desktop_trial_v1", Stage: "first_connect", IdentityHash: strings.Repeat("a", 64), ClaimId: claim.Id + 1, CreatedAt: now}
					require.Error(t, db.Create(duplicateUse).Error, "the (campaign, stage, identity) unique index must hold on "+dialect)
					key := &model.DesktopIssuedKey{TokenId: 601, UserId: 501, SessionId: "sess", Attested: true, CreatedAt: now}
					require.NoError(t, db.Create(key).Error)
					require.NoError(t, db.Where(model.DesktopIssuedKey{TokenId: 601}).FirstOrCreate(&key).Error)
					var keyCount int64
					require.NoError(t, db.Model(&model.DesktopIssuedKey{}).Where("token_id = ?", 601).Count(&keyCount).Error)
					assert.Equal(t, int64(1), keyCount)

					// 验证三库上哨兵表 OnConflict DoNothing、事务行锁 FOR UPDATE、预算汇总与单 IP 去重统计。
					require.NoError(t, db.Transaction(func(tx *gorm.DB) error {
						for range 2 {
							if err := tx.Clauses(clause.OnConflict{DoNothing: true}).Create(&model.DesktopRewardBudget{Campaign: "desktop_trial_v1", UpdatedAt: now}).Error; err != nil {
								return err
							}
						}
						lockTx := tx
						if dialect != "sqlite" {
							lockTx = tx.Clauses(clause.Locking{Strength: "UPDATE"})
						}
						var sentinel model.DesktopRewardBudget
						return lockTx.Where("campaign = ?", "desktop_trial_v1").First(&sentinel).Error
					}))

					var usage struct {
						ClaimCount int64 `gorm:"column:claim_count"`
						SpentQuota int64 `gorm:"column:spent_quota"`
					}
					require.NoError(t, db.Model(&model.DesktopRewardClaim{}).Select("COUNT(*) AS claim_count, COALESCE(SUM(quota), 0) AS spent_quota").Where("campaign = ?", "desktop_trial_v1").Scan(&usage).Error)
					assert.Equal(t, expectedLegacyCount+1, usage.ClaimCount, "claims must be counted on "+dialect)
					assert.Equal(t, expectedLegacySpent+500, usage.SpentQuota, "claim quotas must be summed on "+dialect)

					claimStage2 := &model.DesktopRewardClaim{Campaign: "desktop_trial_v1", Stage: "first_call", UserId: 501, ClientIp: "203.0.113.10", Quota: 1000, CreatedAt: now}
					require.NoError(t, db.Create(claimStage2).Error)
					var distinctUsers int64
					require.NoError(t, db.Model(&model.DesktopRewardClaim{}).
						Where("campaign = ? AND client_ip = ? AND created_at >= ?", "desktop_trial_v1", "203.0.113.10", model.DesktopRewardDayStartUnix(now)).
						Distinct("user_id").
						Count(&distinctUsers).Error)
					assert.Equal(t, int64(1), distinctUsers, "same user claiming two stages on same IP counts as 1 distinct user on "+dialect)
				})
			}
		})
	}
}

func TestDesktopRewardHardeningBudgetIPLimitEmailAndAttestedKeys(t *testing.T) {
	db, user1 := setupDesktopRewardsTest(t)
	useDesktopRewardsPrice(t, 7)
	day1 := time.Date(2026, 12, 21, 10, 0, 0, 0, time.UTC)
	day2 := day1.Add(24 * time.Hour)

	createUser := func(name string, email string, attested bool, tokenId int) *model.User {
		u := &model.User{
			Username: name, Password: "x", AffCode: name, Role: common.RoleCommonUser,
			Status: common.UserStatusEnabled, Group: "default", AuthVersion: 1, Email: email,
		}
		require.NoError(t, db.Create(u).Error)
		require.NoError(t, model.RegisterDesktopIssuedKey(tokenId, u.Id, "sess-"+name, attested, day1.Unix()))
		return u
	}

	// 1. Gmail 点号与 +tag 别名归一化到同一个 identity_hash。
	gmailA := model.DesktopRewardIdentityHashes(&model.User{Email: "a.b.c+tag1@googlemail.com"}, []string{"email"})
	gmailB := model.DesktopRewardIdentityHashes(&model.User{Email: "ABC@gmail.com"}, []string{"email"})
	assert.Equal(t, gmailA, gmailB, "gmail dots, +tag, and googlemail domain must normalize identically")

	// 2. 日预算 2 元、总预算 3 元、单 IP 每日限 2 人。
	useDesktopRewardsSetting(t, map[string]string{
		"enabled":                  "true",
		"first_connect_amount_cny": "1",
		"first_call_amount_cny":    "2",
		"first_call_min_cost_cny":  "0.2",
		"daily_budget_cny":         "2",
		"total_budget_cny":         "3",
		"max_claims_per_ip_daily":  "2",
	})
	require.NoError(t, model.RegisterDesktopIssuedKey(301, user1.Id, "sess-1", true, day1.Unix()))
	user2 := createUser("u2", "u2@example.com", true, 302)
	user3 := createUser("u3", "u3@example.com", true, 303)
	user4 := createUser("u4", "u4@example.com", true, 304)

	// day1：user1 与 user2 各领 1 元（共 2 元），打满日预算。
	_, err := ClaimDesktopRewardForStage(setting.DesktopRewardStageFirstConnect, desktopRewardIdentity(user1.Id, "s1"), "203.0.113.1", day1)
	require.NoError(t, err)
	_, err = ClaimDesktopRewardForStage(setting.DesktopRewardStageFirstConnect, desktopRewardIdentity(user2.Id, "s2"), "203.0.113.1", day1)
	require.NoError(t, err)

	// day1：日预算已满，user3（即便换 IP）被熔断，且概览页显示已过期。
	_, err = ClaimDesktopRewardForStage(setting.DesktopRewardStageFirstConnect, desktopRewardIdentity(user3.Id, "s3"), "203.0.113.2", day1)
	assert.Equal(t, "reward_campaign_ended", desktopRewardsErrorCode(t, err))
	overview, err := DesktopRewardOverview(user3.Id, day1)
	require.NoError(t, err)
	require.NotEmpty(t, overview.Rewards)
	assert.Equal(t, DesktopRewardStatusExpired, overview.Rewards[0].Status)

	// 放大日预算测单 IP 每日限 2 人：user1 和 user2 已占满 203.0.113.1，user3 同 IP 被拒 429，换 IP 可过。
	useDesktopRewardsSetting(t, map[string]string{"daily_budget_cny": "10", "total_budget_cny": "10"})
	_, err = ClaimDesktopRewardForStage(setting.DesktopRewardStageFirstConnect, desktopRewardIdentity(user3.Id, "s3"), "203.0.113.1", day1)
	assert.Equal(t, "reward_ip_limit_reached", desktopRewardsErrorCode(t, err))
	assert.Equal(t, 429, DesktopRewardHTTPStatus("reward_ip_limit_reached"))

	// user1 在同一 IP 领第二档属于同一个人，不受其他用户 IP 上限误伤。
	minQuota, err := model.DesktopRewardQuotaForCny(0.2)
	require.NoError(t, err)
	require.NoError(t, db.Create(&model.Log{
		UserId: user1.Id, CreatedAt: day1.Unix(), Type: model.LogTypeConsume,
		TokenName: "t", TokenId: 301, PromptTokens: 2500, CompletionTokens: 100, Quota: minQuota,
	}).Error)
	_, err = ClaimDesktopRewardForStage(setting.DesktopRewardStageFirstCall, desktopRewardIdentity(user1.Id, "s1"), "203.0.113.1", day1)
	require.NoError(t, err)

	// 跨天（day2）：同一 IP 计数重置，user3 顺利领取；但把总预算卡到 5 元（当前已发 1+1+2+1=5 元）后 user4 被总预算熔断。
	useDesktopRewardsSetting(t, map[string]string{"total_budget_cny": "5"})
	_, err = ClaimDesktopRewardForStage(setting.DesktopRewardStageFirstConnect, desktopRewardIdentity(user3.Id, "s3"), "203.0.113.1", day2)
	require.NoError(t, err)
	_, err = ClaimDesktopRewardForStage(setting.DesktopRewardStageFirstConnect, desktopRewardIdentity(user4.Id, "s4"), "203.0.113.9", day2)
	assert.Equal(t, "reward_campaign_ended", desktopRewardsErrorCode(t, err))

	// 3. 开启 require_attestation 后，旧的未验签密钥（attested=false）不再具备资格；禁用用户直接拒绝。
	useDesktopRewardsSetting(t, map[string]string{"total_budget_cny": "100", "daily_budget_cny": "100", "require_attestation": "true"})
	unattested := createUser("u5", "u5@example.com", false, 305)
	_, err = ClaimDesktopRewardForStage(setting.DesktopRewardStageFirstConnect, desktopRewardIdentity(unattested.Id, "s5"), "203.0.113.5", day2)
	assert.Equal(t, "reward_not_claimable", desktopRewardsErrorCode(t, err))

	require.NoError(t, db.Model(&model.User{}).Where("id = ?", user4.Id).Update("status", common.UserStatusDisabled).Error)
	_, err = ClaimDesktopRewardForStage(setting.DesktopRewardStageFirstConnect, desktopRewardIdentity(user4.Id, "s4"), "203.0.113.9", day2)
	assert.Equal(t, "desktop_session_required", desktopRewardsErrorCode(t, err))
}
