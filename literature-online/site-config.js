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
  // 订阅者自带 AI 额度的加密公钥（RSA-OAEP / SHA-256，SPKI base64）。
  // 浏览器只用它加密，明文 key 不离开本机；私钥只存在于 GitHub Actions 的
  // SUBSCRIBER_KEY_PRIVATE Secret，数据库被拖走也解不开。
  subscriber: {
    publicKey: "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAzxBHjXibj57c7p3Xvcc24Yig0Wtg/A7KPac9wBedQUxeoiGzWZ5iOD2X9wu9soQSad71INrnZWejJCxXw+S4AvqvTlRPHouDW179H/2nq1kBGiSCEHyxYfqn1Fs3vM1mZhr08sloxFwYkOICUtzWPGXYBGnq6pnngAaGuv08s1sVTA1PcLnXaYK6J8LXWqyB8APtQ7NiciWR6tU/aylxi+PJMy6k2Navg+Ek68glrqCoUhLHhR0ccde9TkZQs+ZXsGW5oebNRMxCluJyH2MnEmuwjTSXJhhvxpGsIQqMnTKs85CS82Kq4lXi3QzsPonvYr4IVNFv4y+y9bxvgGEelQIDAQAB"
  },
  // 数据源跨域接管：站点页面跑在托管域名（云端只认这个 Origin），每天的 data.json /
  // index.json / chunks / search 由 GitHub Actions 更新到 GitHub Pages，
  // 这里让页面去 Pages 取数据（Pages 返回 Access-Control-Allow-Origin: *）。
  // 键是「页面所在 Origin」，值是数据根地址；没有匹配项就用同目录静态文件。
  dataBaseByOrigin: {
    "https://literature-online.app.workbuddy.host": "https://a328627215-blip.github.io/lit-daily"
  },
  // 订阅写入的「合法来源」：云端数据库按 Origin 白名单放行，只有托管域名能写。
  // 其它域名（如 GitHub Pages）上打开时，订阅卡改成引导去这里填写。
  subscribeOrigin: "https://literature-online.app.workbuddy.host",
  subscribeUrl: "https://literature-online.app.workbuddy.host/?sharecode=VSY5O7I52R#subscribe",
  pollIntervalMs: 15000
};
