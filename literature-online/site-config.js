// 站点运行配置。
// 部署在 WorkBuddy 托管时保持 cloud.enabled = true，点赞/浏览记录、关键词偏好、
// 邮件订阅与 sync_state 轮询都依赖它；publishableKey 是公开的只读凭据，
// 真正的写权限由云端 RLS 策略控制（articles 表仅有 SELECT 策略）。
// 若要分发一份"纯离线、双击即用"的副本，把 enabled 改成 false 即可。
window.SITE_CONFIG = {
  cloud: {
    enabled: true,
    endpoint: "https://literature-online.app.workbuddy.host",
    oauthRelayBaseUrl: "https://www.workbuddy.cn/v2/as/genie-baas/oauth",
    publishableKey: "wbpk_uKjisjeU1ccXmC5ZOw0TC4_CVNXYB6ezHDJ9jBJHDUQBcPU2LCUy44N"
  },
  pollIntervalMs: 15000
};
