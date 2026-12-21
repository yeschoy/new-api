package model

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"math"
	"strconv"
	"strings"
	"time"

	"github.com/QuantumNous/new-api/common"
	"github.com/QuantumNous/new-api/setting/operation_setting"
	"github.com/shopspring/decimal"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

// DesktopIssuedKey 记录「由桌面客户端登录会话创建的站点密钥」。只有出现在
// 这张表里的 token 才参与试用奖励的资格判断；token 被删除时记录保留（主键
// 是 token id，历史事实不随之消失），所以不做任何级联删除。
type DesktopIssuedKey struct {
	TokenId   int    `gorm:"primaryKey"`
	UserId    int    `gorm:"not null;index"`
	SessionId string `gorm:"type:varchar(64);not null"`
	Attested  bool   `gorm:"not null"`
	CreatedAt int64  `gorm:"type:bigint;not null"`
}

// DesktopRewardClaim 是一次成功领取。同一活动同一档位同一用户最多一行，由
// 唯一索引兜底，先到先得。
type DesktopRewardClaim struct {
	Id        int    `gorm:"primaryKey;autoIncrement"`
	Campaign  string `gorm:"type:varchar(32);not null;uniqueIndex:ux_desktop_reward_claim_user,priority:1;index:idx_desktop_reward_claim_ip,priority:1"`
	Stage     string `gorm:"type:varchar(32);not null;uniqueIndex:ux_desktop_reward_claim_user,priority:2"`
	UserId    int    `gorm:"not null;uniqueIndex:ux_desktop_reward_claim_user,priority:3"`
	ClientIp  string `gorm:"type:varchar(64);not null;default:'';index:idx_desktop_reward_claim_ip,priority:2"`
	Quota     int    `gorm:"not null"`
	CreatedAt int64  `gorm:"type:bigint;not null;index:idx_desktop_reward_claim_ip,priority:3"`
}

// DesktopRewardIdentityUse 是「同一身份在同一档位只能被使用一次」的占位记
// 录，IdentityHash 是 provider:identifier 的 sha256，避免在去重表里保存原
// 始身份值。
type DesktopRewardIdentityUse struct {
	Id           int    `gorm:"primaryKey;autoIncrement"`
	Campaign     string `gorm:"type:varchar(32);not null;uniqueIndex:ux_desktop_reward_identity_use,priority:1"`
	Stage        string `gorm:"type:varchar(32);not null;uniqueIndex:ux_desktop_reward_identity_use,priority:2"`
	IdentityHash string `gorm:"type:varchar(128);not null;uniqueIndex:ux_desktop_reward_identity_use,priority:3"`
	ClaimId      int    `gorm:"not null"`
	CreatedAt    int64  `gorm:"type:bigint;not null"`
}

// DesktopRewardBudget 是活动级行锁哨兵表（每个 campaign 仅一行）。在开启
// 预算上限或单 IP 日上限时，发奖事务先锁此行再锁 User，既串行化跨用户
// 预算/IP 计数防止并发穿透，又保证全局锁序一致不产生死锁。
type DesktopRewardBudget struct {
	Campaign  string `gorm:"primaryKey;type:varchar(32)"`
	UpdatedAt int64  `gorm:"type:bigint;not null"`
}

// DesktopRewardClaimGuard 封装发奖事务内的预算与单 IP 日人数防护参数。
type DesktopRewardClaimGuard struct {
	ClientIP            string
	TotalBudgetQuota    int64
	DailyBudgetQuota    int64
	MaxClaimsPerIPDaily int
}

var (
	ErrDesktopRewardAlreadyClaimed  = errors.New("desktop reward already claimed")
	ErrDesktopRewardIdentityUsed    = errors.New("desktop reward identity already used")
	ErrDesktopRewardQuotaOverflow   = errors.New("desktop reward quota exceeds wallet limit")
	ErrDesktopRewardBudgetExhausted = errors.New("desktop reward budget exhausted")
	ErrDesktopRewardIPLimitReached  = errors.New("desktop reward ip daily limit reached")
)

// RegisterDesktopIssuedKey 幂等登记一枚桌面客户端创建的密钥。重复登记（同
// 一 token 重试）保留首行；登记失败只影响奖励资格，不影响密钥本身。
func RegisterDesktopIssuedKey(tokenId int, userId int, sessionId string, attested bool, now int64) error {
	if tokenId <= 0 || userId <= 0 {
		return errors.New("invalid desktop issued key")
	}
	record := DesktopIssuedKey{
		TokenId:   tokenId,
		UserId:    userId,
		SessionId: sessionId,
		Attested:  attested,
		CreatedAt: now,
	}
	return DB.Where(DesktopIssuedKey{TokenId: tokenId}).FirstOrCreate(&record).Error
}

// HasDesktopIssuedKey 判断用户是否至少有一枚桌面客户端创建的密钥。
// requireAttested 为 true 时只认经官方挑战签名验过的密钥，防止关闭签名期间
// 刷出的旧密钥在开启签名后继续过关。
func HasDesktopIssuedKey(userId int, requireAttested bool) (bool, error) {
	if userId <= 0 {
		return false, nil
	}
	query := DB.Model(&DesktopIssuedKey{}).Where("user_id = ?", userId)
	if requireAttested {
		query = query.Where("attested = ?", true)
	}
	var count int64
	err := query.Count(&count).Error
	return count > 0, err
}

// DesktopIssuedKeyTokenIds 返回用户全部桌面密钥的 token id，用于跨库查消
// 费日志（日志可能在独立 LOG_DB，不能与主库 JOIN）。
func DesktopIssuedKeyTokenIds(userId int, requireAttested bool) ([]int, error) {
	if userId <= 0 {
		return nil, nil
	}
	query := DB.Select("token_id").Where("user_id = ?", userId)
	if requireAttested {
		query = query.Where("attested = ?", true)
	}
	var keys []DesktopIssuedKey
	if err := query.Find(&keys).Error; err != nil {
		return nil, err
	}
	ids := make([]int, 0, len(keys))
	for _, key := range keys {
		ids = append(ids, key.TokenId)
	}
	return ids, nil
}

// UserHasClaimedDesktopReward 判断用户在某活动某档位是否已领取。
func UserHasClaimedDesktopReward(campaign string, stage string, userId int) (bool, error) {
	if userId <= 0 {
		return false, nil
	}
	var count int64
	err := DB.Model(&DesktopRewardClaim{}).
		Where("campaign = ? AND stage = ? AND user_id = ?", campaign, stage, userId).
		Count(&count).Error
	return count > 0, err
}

// DesktopRewardIdentityHashes 把用户已绑定的身份折算成去重哈希。只收配置
// 允许的 provider；一个身份值只会产生一个哈希（不同 provider 出现相同哈希
// 时按一次处理）。
func DesktopRewardIdentityHashes(user *User, providers []string) []string {
	if user == nil {
		return nil
	}
	hashes := make([]string, 0, len(providers))
	seen := make(map[string]bool, len(providers))
	for _, provider := range providers {
		identity := desktopRewardIdentityValue(user, provider)
		if identity == "" {
			continue
		}
		digest := sha256.Sum256([]byte("desktop_reward:" + provider + ":" + identity))
		value := hex.EncodeToString(digest[:])
		if seen[value] {
			continue
		}
		seen[value] = true
		hashes = append(hashes, value)
	}
	return hashes
}

func normalizeDesktopRewardEmail(raw string) string {
	email := strings.ToLower(strings.TrimSpace(raw))
	local, domain, ok := strings.Cut(email, "@")
	if !ok || local == "" || domain == "" {
		return email
	}
	local, _, _ = strings.Cut(local, "+")
	if domain == "gmail.com" || domain == "googlemail.com" {
		domain = "gmail.com"
		local = strings.ReplaceAll(local, ".", "")
	}
	if local == "" {
		return email
	}
	return local + "@" + domain
}

func desktopRewardIdentityValue(user *User, provider string) string {
	switch provider {
	case "email":
		return normalizeDesktopRewardEmail(user.Email)
	case "wechat":
		return strings.TrimSpace(user.WeChatId)
	case "github":
		return strings.TrimSpace(user.GitHubId)
	case "linuxdo":
		return strings.TrimSpace(user.LinuxDOId)
	case "telegram":
		return strings.TrimSpace(user.TelegramId)
	case "oidc":
		return strings.TrimSpace(user.OidcId)
	default:
		return ""
	}
}

// DesktopRewardQuotaForCny 把配置的人民币金额按站点充值换算折成钱包额度：
// quota = cny / Price * QuotaPerUnit，与用户充值同样的口径。Price 无效或
// 换算失败时返回错误，调用方不得入账。
func DesktopRewardQuotaForCny(amountCny float64) (int, error) {
	if amountCny <= 0 || math.IsNaN(amountCny) || math.IsInf(amountCny, 0) {
		return 0, errors.New("desktop reward amount must be positive")
	}
	price := operation_setting.Price
	if price <= 0 || math.IsNaN(price) || math.IsInf(price, 0) {
		return 0, errors.New("desktop reward conversion needs a positive price")
	}
	cny := decimal.NewFromFloat(amountCny)
	dPrice := decimal.NewFromFloat(price)
	quotaPerUnit := decimal.NewFromFloat(common.QuotaPerUnit)
	return common.WalletQuotaFromDecimalStrict(cny.Div(dPrice).Mul(quotaPerUnit))
}

// DesktopRewardDayStartUnix 返回 unix 秒对应的 UTC 当日零点，用于每日预算
// 与单 IP 每日人数窗口统计。
func DesktopRewardDayStartUnix(now int64) int64 {
	return time.Unix(now, 0).UTC().Truncate(24 * time.Hour).Unix()
}

func normalizeDesktopRewardClientIP(ip string) string {
	ip = strings.TrimSpace(ip)
	if len(ip) > 64 {
		return ip[:64]
	}
	return ip
}

type desktopRewardBudgetUsage struct {
	ClaimCount int64 `gorm:"column:claim_count"`
	SpentQuota int64 `gorm:"column:spent_quota"`
}

func loadDesktopRewardBudgetUsageTx(tx *gorm.DB, campaign string, sinceUnix int64) (desktopRewardBudgetUsage, error) {
	query := tx.Model(&DesktopRewardClaim{}).
		Select("COUNT(*) AS claim_count, COALESCE(SUM(quota), 0) AS spent_quota").
		Where("campaign = ?", campaign)
	if sinceUnix > 0 {
		query = query.Where("created_at >= ?", sinceUnix)
	}
	var usage desktopRewardBudgetUsage
	if err := query.Scan(&usage).Error; err != nil {
		return desktopRewardBudgetUsage{}, err
	}
	return usage, nil
}

// desktopRewardExceedsBudget 判断本次发放后是否超出预算。单次领奖金额折算
// 额度按四舍五入取整（单笔至多偏高 0.5 额度），预算上限取整至多偏低 0.5
// 额度；对已有笔数产生的累计取整误差容忍至多 (已有笔数+2)/2 额度且严格
// 小于单笔 quota，避免整数人民币预算因 1 额度舍入差被提前卡死，同时绝不
// 多发一整笔奖励。
func desktopRewardExceedsBudget(usage desktopRewardBudgetUsage, quota int, budgetQuota int64) bool {
	if budgetQuota <= 0 {
		return false
	}
	if quota <= 0 {
		return true
	}
	tolerance := int64(0)
	if usage.ClaimCount > 0 {
		tolerance = min((usage.ClaimCount+2)/2, int64(quota-1))
	}
	return usage.SpentQuota+int64(quota) > budgetQuota+tolerance
}

// DesktopRewardBudgetExhausted 用于概览页判断当前总预算或今日预算是否已不足
// 以覆盖一档奖励；真实发奖仍以事务行锁内的判断为准。
func DesktopRewardBudgetExhausted(campaign string, quota int, now int64, totalBudgetQuota int64, dailyBudgetQuota int64) (bool, error) {
	if quota <= 0 {
		return true, nil
	}
	if totalBudgetQuota > 0 {
		usage, err := loadDesktopRewardBudgetUsageTx(DB, campaign, 0)
		if err != nil {
			return false, err
		}
		if desktopRewardExceedsBudget(usage, quota, totalBudgetQuota) {
			return true, nil
		}
	}
	if dailyBudgetQuota > 0 {
		dailyUsage, err := loadDesktopRewardBudgetUsageTx(DB, campaign, DesktopRewardDayStartUnix(now))
		if err != nil {
			return false, err
		}
		if desktopRewardExceedsBudget(dailyUsage, quota, dailyBudgetQuota) {
			return true, nil
		}
	}
	return false, nil
}

// ClaimDesktopReward 在一个事务里完成「预算/IP 防护 + 占位 + 身份去重 +
// 不可退额度入账 + 余额更新」，与 UserCheckin 同一范式。并发双击由两个唯一
// 索引兜底；跨用户并发穿透预算/IP 上限由 DesktopRewardBudget 行锁串行化兜底。
// 返回领取记录和入账后的新余额。
func ClaimDesktopReward(campaign string, stage string, userId int, identityHashes []string, quota int, now int64, guard DesktopRewardClaimGuard) (*DesktopRewardClaim, int, error) {
	if quota <= 0 || quota > common.MaxWalletQuota {
		return nil, 0, ErrDesktopRewardQuotaOverflow
	}
	clientIP := normalizeDesktopRewardClientIP(guard.ClientIP)
	dayStart := DesktopRewardDayStartUnix(now)
	needsCampaignLock := guard.TotalBudgetQuota > 0 || guard.DailyBudgetQuota > 0 || (guard.MaxClaimsPerIPDaily > 0 && clientIP != "")
	fences, err := acquireUserQuotaMutationFences(userId)
	if err != nil {
		return nil, 0, err
	}
	committed := false
	defer func() { finalizeUserQuotaMutationFences(fences, committed) }()
	claim := &DesktopRewardClaim{}
	newQuota := 0
	err = DB.Transaction(func(tx *gorm.DB) error {
		claim = &DesktopRewardClaim{}
		newQuota = 0
		if needsCampaignLock {
			sentinel := DesktopRewardBudget{Campaign: campaign, UpdatedAt: now}
			if err := tx.Clauses(clause.OnConflict{DoNothing: true}).Create(&sentinel).Error; err != nil {
				return err
			}
			if err := lockForUpdate(tx).Where("campaign = ?", campaign).First(&sentinel).Error; err != nil {
				return err
			}
			if guard.TotalBudgetQuota > 0 {
				usage, err := loadDesktopRewardBudgetUsageTx(tx, campaign, 0)
				if err != nil {
					return err
				}
				if desktopRewardExceedsBudget(usage, quota, guard.TotalBudgetQuota) {
					return ErrDesktopRewardBudgetExhausted
				}
			}
			if guard.DailyBudgetQuota > 0 {
				dailyUsage, err := loadDesktopRewardBudgetUsageTx(tx, campaign, dayStart)
				if err != nil {
					return err
				}
				if desktopRewardExceedsBudget(dailyUsage, quota, guard.DailyBudgetQuota) {
					return ErrDesktopRewardBudgetExhausted
				}
			}
			if guard.MaxClaimsPerIPDaily > 0 && clientIP != "" {
				var distinctUsers int64
				if err := tx.Model(&DesktopRewardClaim{}).
					Where("campaign = ? AND client_ip = ? AND created_at >= ? AND user_id <> ?", campaign, clientIP, dayStart, userId).
					Distinct("user_id").
					Count(&distinctUsers).Error; err != nil {
					return err
				}
				if distinctUsers >= int64(guard.MaxClaimsPerIPDaily) {
					return ErrDesktopRewardIPLimitReached
				}
			}
		}
		var claimedCount int64
		if err := tx.Model(&DesktopRewardClaim{}).
			Where("campaign = ? AND stage = ? AND user_id = ?", campaign, stage, userId).
			Count(&claimedCount).Error; err != nil {
			return err
		}
		if claimedCount > 0 {
			return ErrDesktopRewardAlreadyClaimed
		}
		if len(identityHashes) > 0 {
			var usedCount int64
			if err := tx.Model(&DesktopRewardIdentityUse{}).
				Where("campaign = ? AND stage = ? AND identity_hash IN ?", campaign, stage, identityHashes).
				Count(&usedCount).Error; err != nil {
				return err
			}
			if usedCount > 0 {
				return ErrDesktopRewardIdentityUsed
			}
		}
		claim = &DesktopRewardClaim{
			Campaign:  campaign,
			Stage:     stage,
			UserId:    userId,
			ClientIp:  clientIP,
			Quota:     quota,
			CreatedAt: now,
		}
		if err := tx.Create(claim).Error; err != nil {
			if isDesktopRewardUniqueViolation(err) {
				return ErrDesktopRewardAlreadyClaimed
			}
			return err
		}
		for _, identityHash := range identityHashes {
			use := &DesktopRewardIdentityUse{
				Campaign:     campaign,
				Stage:        stage,
				IdentityHash: identityHash,
				ClaimId:      claim.Id,
				CreatedAt:    now,
			}
			if err := tx.Create(use).Error; err != nil {
				if isDesktopRewardUniqueViolation(err) {
					return ErrDesktopRewardIdentityUsed
				}
				return err
			}
		}
		var user User
		if err := lockForUpdate(tx).Select("id", "quota").Where("id = ?", userId).First(&user).Error; err != nil {
			return err
		}
		if user.Quota < 0 || user.Quota > common.MaxWalletQuota-quota {
			return ErrDesktopRewardQuotaOverflow
		}
		if err := recordWalletRefundCreditTx(tx, user, walletRefundNonrefundable, "desktop_reward", int64(claim.Id), int64(quota), stage); err != nil {
			return err
		}
		result := tx.Model(&User{}).Where("id = ?", userId).
			Update("quota", gorm.Expr("quota + ?", quota))
		if result.Error != nil || result.RowsAffected != 1 {
			return errors.New("desktop reward failed to update quota")
		}
		newQuota = user.Quota + quota
		return fences.verify()
	})
	if err != nil {
		return nil, 0, err
	}
	committed = true
	syncCreditUserQuotaCache(fences, userId, quota, "desktop_reward")
	return claim, newQuota, nil
}

func isDesktopRewardUniqueViolation(err error) bool {
	if err == nil {
		return false
	}
	message := strings.ToLower(err.Error())
	return strings.Contains(message, "unique constraint") ||
		strings.Contains(message, "duplicate entry") ||
		strings.Contains(message, "duplicate key")
}

// UserHasQualifyingDesktopCall 判断窗口期内是否有一条桌面密钥产生的成功
// 计费请求，其总 token 数（prompt + completion + 缓存读写）超过门槛。缓存
// token 记在日志 other 扁平 JSON 的 cache_tokens / cache_write_tokens 里，
// 无法跨库 SQL 化，只能取回逐条解析。
//
// 扫描按 id 倒序分页，最多看 desktopRewardMaxScannedRows 条：真实用户满足
// 条件的调用几乎必然出现在最近几千条里；这条上限只影响极端调用量下的判定
// 及时性，不影响正确性之外的行为。
func UserHasQualifyingDesktopCall(tokenIds []int, sinceUnix int64, thresholdTokens int, minCostQuota int) (bool, error) {
	if len(tokenIds) == 0 || thresholdTokens < 1 || sinceUnix <= 0 {
		return false, nil
	}
	const pageSize = 200
	scanned := 0
	order := "id desc"
	if common.UsingLogDatabase(common.DatabaseTypeClickHouse) {
		order = clickHouseLogOrder("")
	}
	query := LOG_DB.Model(&Log{}).
		Select("id", "prompt_tokens", "completion_tokens", "quota", "other").
		Where("type = ? AND token_id IN ? AND created_at >= ?", LogTypeConsume, tokenIds, sinceUnix).
		Order(order)
	hasQualifyingTokenCall := false
	for scanned < desktopRewardMaxScannedRows {
		var rows []Log
		if err := query.Limit(pageSize).Offset(scanned).Find(&rows).Error; err != nil {
			return false, err
		}
		for _, row := range rows {
			if minCostQuota > 0 && row.Quota <= 0 {
				continue
			}
			if desktopCallTotalTokens(row.PromptTokens, row.CompletionTokens, row.Other) > thresholdTokens {
				hasQualifyingTokenCall = true
				break
			}
		}
		if hasQualifyingTokenCall {
			break
		}
		scanned += len(rows)
		if len(rows) < pageSize {
			break
		}
	}
	if !hasQualifyingTokenCall {
		return false, nil
	}
	if minCostQuota <= 0 {
		return true, nil
	}
	var windowSpendQuota int64
	if err := LOG_DB.Model(&Log{}).
		Select("COALESCE(SUM(quota), 0)").
		Where("type = ? AND token_id IN ? AND created_at >= ?", LogTypeConsume, tokenIds, sinceUnix).
		Scan(&windowSpendQuota).Error; err != nil {
		return false, err
	}
	return windowSpendQuota >= int64(minCostQuota), nil
}

const desktopRewardMaxScannedRows = 2000

// desktopCallTotalTokens 计算单条消费日志的总 token。缓存值可能被不同引擎
// 往返序列化成浮点写法，用原始文本解析并只接受安全范围的整数，坏值按 0 处
// 理（宁可漏判门槛也不放大）。
func desktopCallTotalTokens(promptTokens int, completionTokens int, other string) int {
	total := promptTokens + completionTokens
	if total < 0 {
		return 0
	}
	if other == "" {
		return total
	}
	var fields map[string]common.RawMessage
	if err := common.UnmarshalJsonStr(other, &fields); err != nil {
		return total
	}
	for _, key := range []string{"cache_tokens", "cache_write_tokens"} {
		raw, ok := fields[key]
		if !ok {
			continue
		}
		value, err := strconv.Atoi(strings.TrimSpace(string(raw)))
		if err != nil || value <= 0 || value > 1_000_000_000 {
			continue
		}
		if total+value < 0 {
			return 0
		}
		total += value
	}
	return total
}

// DesktopRewardEligibility 汇总一次资格判断所需的查询结果，供服务层组装
// 面向客户端的档位状态。
type DesktopRewardEligibility struct {
	HasIssuedKey      bool
	HasQualifyingCall bool
}

// LoadDesktopRewardEligibility 一次读出两档资格所需的数据。first_connect
// 只看 HasIssuedKey；first_call 还要 HasQualifyingCall。
func LoadDesktopRewardEligibility(userId int, windowStart int64, thresholdTokens int, minCostQuota int, requireAttested bool) (DesktopRewardEligibility, error) {
	eligibility := DesktopRewardEligibility{}
	hasKey, err := HasDesktopIssuedKey(userId, requireAttested)
	if err != nil {
		return eligibility, err
	}
	eligibility.HasIssuedKey = hasKey
	if !hasKey {
		return eligibility, nil
	}
	tokenIds, err := DesktopIssuedKeyTokenIds(userId, requireAttested)
	if err != nil {
		return eligibility, err
	}
	eligibility.HasQualifyingCall, err = UserHasQualifyingDesktopCall(tokenIds, windowStart, thresholdTokens, minCostQuota)
	return eligibility, err
}
