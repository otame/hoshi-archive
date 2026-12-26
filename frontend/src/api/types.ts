// 前端使用的接口类型：由 schema.ts（npm run gen:api 从后端接口文档生成）取出并起好名字。
// 后端模型都允许额外字段，生成的类型因此带有 [key: string]: unknown。这里去掉这种
// 签名，只留文档里写明的字段：读一个文档里没有的字段会直接报类型错误，而不是悄悄得到
// unknown。确实需要的字段应先写进 backend/schemas 的模型，再重新生成。
import type { components, paths } from "./schema";

type Schemas = components["schemas"];

/** 去掉模型对象上 extra="allow" 带来的 [key: string]: unknown，逐层处理。
 *  只有索引签名、没有具名字段的对象（dict[str, ...]）保持原样。 */
type DeclaredKeys<T> = keyof {
  [K in keyof T as string extends K ? never : number extends K ? never : K]: 0;
};
export type Known<T> = T extends readonly (infer U)[]
  ? Known<U>[]
  : T extends object
    ? [DeclaredKeys<T>] extends [never]
      ? T
      : { [K in keyof T as K extends DeclaredKeys<T> ? K : never]: Known<T[K]> }
    : T;

type Model<Name extends keyof Schemas> = Known<Schemas[Name]>;
/** 写在接口上、没有单独起名的 JSON 请求体（同一接口还收 multipart 上传的那几个）。 */
type JsonBodyOf<Operation> = Operation extends {
  requestBody?: { content: { "application/json": infer Body } };
}
  ? Known<Body>
  : never;

// ---- 设置 ----
export type Settings = Model<"SettingsView">;
export type PathMapping = Model<"PathMapping">;
export type U2Status = Model<"U2Status">;
export type AccessToken = Model<"AccessToken">;
export type AccessTokenList = Model<"AccessTokenList">;
export type AccessTokenCreated = Model<"AccessTokenCreated">;
export type U2Captcha = Model<"U2Captcha">;
export type U2Login = Model<"U2Login">;

// ---- 应用内更新 ----
export type UpdateStatus = Model<"UpdateStatus">;
export type UpdateAvailable = Model<"UpdateAvailable">;
export type UpdateJob = Model<"UpdateJob">;
export type UpdateResult = Model<"UpdateResult">;
export type UpdateInstall = Model<"UpdateInstall">;

// ---- 片单 ----
export type CollectionList = Model<"CollectionList">;
export type ArchiveOptions = Model<"ArchiveOptions">;
export type ArchiveExpansion = Model<"ArchiveExpansion">;
export type OtherFilms = Model<"OtherFilms">;
export type OtherFilmItem = Model<"OtherFilm">;
export type FilmShare = Model<"FilmShare">;
export type CollectionSummary = Model<"CollectionSummary">;
export type CollectionDetail = Model<"CollectionDetail">;
export type AdoptionState = Model<"AdoptionState">;
export type EpisodeRelinkOverview = Model<"EpisodeRelinkOverview">;
export type EpisodeRelinkResult = Model<"EpisodeRelinkResult">;
export type TransferRemovalPreview = Model<"TransferRemovalPreview">;
export type EditionCompareReport = Model<"EditionCompareReport">;
export type CollectionSibling = Model<"CollectionSibling">;
/** 列表和详情共有的字段；两处都能用的组件收这个。 */
export type CollectionBase = CollectionSummary | CollectionDetail;
export type CollectionReport = Model<"CollectionReport">;
export type EntryMode = Model<"EntryMode">;
export type MappingProgress = Model<"MappingProgress">;
export type FontPackage = Model<"FontPackage">;
export type FontsSummary = Model<"FontsSummary">;
export type ReportRow = Model<"ReportRow">;
export type AudioTracks = Model<"AudioTracks">;
export type AudioNote = Model<"AudioNote">;
export type SubtitleOpening = Model<"SubtitleOpening">;
export type ReportVideo = Model<"ReportVideo">;
export type ReportTransfer = Model<"ReportTransfer">;
export type TransferBatch = Model<"TransferBatch">;
export type TransferRemoval = Model<"TransferRemoval">;
export type TransferBoost = Model<"TransferBoost">;
export type PackPart = Model<"PackPart">;
export type PackCoverage = Model<"PackCoverage">;
export type PackCheck = Model<"PackCheck">;
export type ManifestFetch = Model<"ManifestFetch">;
export type ManifestFetched = Model<"ManifestFetched">;
export type WorkInspect = Model<"WorkInspect">;
export type Progress = Model<"Progress">;
export type DownloadProgress = Model<"DownloadProgress">;
export type Readiness = Model<"Readiness">;
export type EpisodeReadiness = Model<"EpisodeReadiness">;
export type WatchState = Model<"WatchState">;
export type Target = Model<"Target">;
export type Work = Model<"Work">;
export type HistoryEntry = Model<"HistoryEntry">;
export type UpgradeWatch = Model<"UpgradeWatch">;
export type SubtitleAutofill = Model<"SubtitleAutofill">;

// ---- 追番 ----
export type Subscription = Model<"Subscription">;
export type SubscriptionBrief = Model<"SubscriptionBrief">;
export type FeedEntry = Model<"FeedEntry">;
export type FeedItem = Model<"FeedItem">;
export type CollectionSubscription = Model<"CollectionSubscription">;
export type TrackingDashboard = Model<"TrackingDashboard">;
export type TrackingCard = Model<"TrackingCard">;
export type ScheduleDay = Model<"ScheduleDay">;
export type TrackingArrival = Model<"TrackingArrival">;
export type TrackingDecision = Model<"TrackingDecision">;
export type TrackingSummary = Model<"TrackingSummary">;
export type NavBadges = Model<"NavBadges">;

// ---- 动态 ----
export type ActivityQuery = NonNullable<paths["/api/activity"]["get"]["parameters"]["query"]>;
export type ActivityPage = Model<"ActivityPage">;
export type ActivityEvent = Model<"ActivityEvent">;

// ---- 海报墙与首页 ----
export type WallPage = Model<"WallPage">;
export type AiringPage = Model<"AiringPage">;
export type WallCard = Model<"WallCard">;
export type SubjectFavoriteState = Model<"SubjectFavoriteState">;
/** GET /api/plex/status；同样的对象也嵌在海报墙响应的 plex 里。 */
export type PlexStatus = Model<"PlexStatus">;
export type CatalogRefreshStatus = Model<"CatalogRefreshStatus">;
export type PlexSection = Model<"PlexSection">;
/** 设置 → 媒体服务器 →「把 Plex 里已有的作品收进片库」。 */
export type PlexImportOverview = Model<"PlexImportOverview">;
export type PlexImportUnit = Model<"PlexImportUnit">;
export type PlexImportJob = Model<"PlexImportJob">;
export type PlexImportRefresh = Model<"PlexImportRefresh">;
export type SeasonRemapPreview = Model<"SeasonRemapPreview">;
export type SeasonRemapApplyResult = Model<"SeasonRemapApplyResult">;
export type InventoryPairingOverview = Model<"InventoryPairingOverview">;
export type InventoryPairingPreview = Model<"InventoryPairingPreview">;
export type InventoryPairingApplyResult = Model<"InventoryPairingApplyResult">;
export type InventoryReorgUndoResult = Model<"InventoryReorgUndoResult">;
export type Spotlight = Model<"Spotlight">;
export type SpotItem = Model<"SpotItem">;
export type SpotStatus = Model<"SpotStatus">;
export type Shelf = Model<"Shelf">;

// ---- 自动洗版 ----
export type UpgradeOverview = Model<"UpgradeOverview">;
export type SeasonEndOverview = Model<"SeasonEndOverview">;
export type SeasonEndItem = Model<"SeasonEndItem">;
export type UpgradeItem = Model<"UpgradeItem">;

// ---- 请求体 ----
// 同样只留文档里写明的字段：对象字面量多写或拼错键名时 tsc 会报错。
export type WorkRef = Model<"WorkRef">;
export type DownloadPolicy = Model<"DownloadPolicy">;
export type FeedSpec = Model<"FeedSpec">;
export type TrackingRules = Model<"TrackingRules">;
export type CollectionCreate = Model<"CollectionCreate">;
export type SubjectFavorite = Model<"SubjectFavorite">;
export type SourceCleanupPreview = Model<"SourceCleanupPreview">;
export type SourceCleanupRun = Model<"SourceCleanupRun">;
export type CloudBoostMany = Model<"CloudBoostMany">;
export type CompareOrderRequest = Model<"CompareOrderRequest">;
export type IssueDecision = Model<"IssueDecision">;
export type Conflict = Model<"Conflict">;
export type ConflictFile = Model<"ConflictFile">;
export type ConflictList = Model<"ConflictList">;
export type DuplicateAudit = Model<"DuplicateAudit">;
export type DuplicateSummary = Model<"DuplicateSummary">;
export type DuplicateGroup = Model<"DuplicateGroup">;
export type DuplicateFile = Model<"DuplicateFile">;
export type DuplicateBlocker = Model<"DuplicateBlocker">;
export type DuplicateSubtitle = Model<"DuplicateSubtitle">;
export type MediaCheckRequest = Model<"MediaCheckRequest">;
export type MediaCheckReport = Model<"MediaCheckReport">;
export type MediaCheckItem = Model<"MediaCheckItem">;
export type MediaCheckCounts = Model<"MediaCheckCounts">;
export type HealthIssue = Model<"HealthIssue">;
export type HealthIssues = Model<"HealthIssues">;
export type SampledWindow = Model<"SampledWindow">;
export type MediaMetadata = Model<"MediaMetadata">;
export type PlanApply = Model<"PlanApply">;
export type PlanSummary = Model<"PlanSummary">;
export type PlanExtra = Model<"PlanExtra">;
export type LibraryFile = Model<"LibraryFile">;
export type SeasonPlanCount = Model<"SeasonPlanCount">;
export type ArcMappingEntry = Model<"ArcMappingEntry">;
export type PlanTask = Model<"PlanTask">;
export type PlanApplied = Model<"PlanApplied">;
export type SubtitleConflict = Model<"SubtitleConflict">;
export type SubtitleFile = Model<"SubtitleFile">;
export type SubtitleCandidate = Model<"SubtitleCandidate">;
export type CloudFailure = Model<"CloudFailure">;
export type ManifestWait = Model<"ManifestWait">;
export type SubtitleInputJson = JsonBodyOf<
  paths["/api/collections/{cid}/subtitle-inputs"]["post"]
>;
export type SettingsPatch = Model<"SettingsPatch">;
export type NamingPreviewRequest = Model<"NamingPreviewRequest">;
export type SiteTest = Model<"SiteTest">;
export type ConnectionTest = Model<"ConnectionTest">;
export type SubscriptionUpsert = Model<"SubscriptionUpsert">;
export type SubscriptionPreviewRequest = Model<"SubscriptionPreviewRequest">;
export type DemoTrackingAdvance = Model<"DemoTrackingAdvance">;
export type SearchStart = Model<"SearchStart">;
export type ReleaseSearch = Model<"ReleaseSearch">;
export type ReleaseItem = Model<"ReleaseItem">;
export type WebDownload = Model<"WebDownload">;
export type WebPick = Model<"WebPick">;
export type WebAccepted = Model<"WebAccepted">;
export type SearchMore = Model<"SearchMore">;
export type WorkSearchStart = Model<"WorkSearchStart">;
export type WorkSearchDownload = Model<"WorkSearchDownload">;
export type TransferSubmit = Model<"TransferSubmit">;
export type TransferReconcile = Model<"TransferReconcile">;
export type SeasonManifestConfirm = Model<"SeasonManifestConfirm">;
export type UpgradeToggle = Model<"UpgradeToggle">;
export type PackPreviewJson = JsonBodyOf<
  paths["/api/collections/{cid}/subtitle-packs/preview"]["post"]
>;
export type PackConfirm = Model<"PackConfirm">;
export type VolumeChapter = Model<"VolumeChapter">;
export type VolumeCandidate = Model<"VolumeCandidate">;
export type VolumeTransferGroup = Model<"VolumeTransferGroup">;
export type VolumeConfirm = Model<"VolumeConfirm">;
export type VolumeConfirmResult = Model<"VolumeConfirmResult">;
export type SpecialChecks = Model<"SpecialChecks">;
export type SpecialCandidate = Model<"SpecialCandidate">;
export type SpecialTargetOption = Model<"SpecialTargetOption">;
export type MediaReviewOverview = Model<"MediaReviewOverview">;
export type SubtitleOnlyEpisode = Model<"SubtitleOnlyEpisode">;
export type SubtitleOnlyVideo = Model<"SubtitleOnlyVideo">;
export type SubtitleOnlyDraftItem = Model<"SubtitleOnlyDraftItem">;
export type SubtitleOnlyOverview = Model<"SubtitleOnlyOverview">;
export type SubtitleOnlyResult = Model<"SubtitleOnlyResult">;
export type SubtitleRepaired = Model<"SubtitleRepaired">;
export type SubtitleOnlyJson = JsonBodyOf<
  paths["/api/collections/{cid}/subtitle-only"]["post"]
>;
export type SubtitlePackSearch = Model<"SubtitlePackSearch">;
export type MovieParts = Model<"MovieParts">;
export type MoviePart = Model<"MoviePart">;
export type PartOption = Model<"PartOption">;
export type MoviePartSubtitles = Model<"MoviePartSubtitles">;
export type SubtitleTiming = Model<"SubtitleTiming">;
export type EndingBranch = Model<"EndingBranch">;
export type SubtitleTimingApply = Model<"SubtitleTimingApply">;
export type DurationCheck = Model<"DurationCheck">;
export type DurationSource = Model<"DurationSource">;
export type ArtworkChoice = Model<"ArtworkChoice">;
export type StoredArtwork = Model<"StoredArtwork">;
export type MatchDecision = Model<"MatchDecision">;
export type SourceTierOverride = Model<"SourceTierOverride">;
