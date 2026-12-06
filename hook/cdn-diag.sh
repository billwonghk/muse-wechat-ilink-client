#!/usr/bin/env bash
# 出网路径诊断：不发任何消息、不唤醒 Muse、不耗 token。
#
# 1. 出网代理是谁（只打印主机和端口，不打印账号密码）。
# 2. 经代理连腾讯两个域名时，看到的证书是谁签的：
#    - 签发者是公共 CA（DigiCert、GlobalSign 等）→ 代理只是转发加密流量（隧道），
#      看不到也改不了请求内容；CDN 返回的 500 出自腾讯。
#    - 签发者是平台自己的 CA → 代理在中间解密（TLS 拦截），它有能力限制请求体大小、
#      自己返回 500。
# 3. 列出可能让 Python 信任额外 CA 的环境变量（存在通常意味着平台做了 TLS 拦截）。
#
# 用法：bash hook/cdn-diag.sh
set -uo pipefail

HOSTS=(novac2c.cdn.weixin.qq.com ilinkai.weixin.qq.com)
PROXY_URL=${HTTPS_PROXY:-${https_proxy:-${HTTP_PROXY:-${http_proxy:-}}}}

echo "== 出网代理 =="
if [ -n "$PROXY_URL" ]; then
  # 去掉协议头和可能的 user:pass@，只留 host:port
  hp=${PROXY_URL#*://}; hp=${hp##*@}; hp=${hp%%/*}
  echo "代理：$hp"
else
  hp=""
  echo "没有设置代理环境变量"
fi

echo
echo "== 可能注入额外 CA 的环境变量（只列名字） =="
for v in SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE CURL_CA_BUNDLE NODE_EXTRA_CA_CERTS; do
  [ -n "${!v:-}" ] && echo "$v 已设置"
done
echo "(以上为空表示都没设)"

command -v openssl >/dev/null || { echo; echo "没有 openssl，跳过证书检查"; exit 0; }
echo
for h in "${HOSTS[@]}"; do
  echo "== $h 的证书 =="
  if [ -n "$hp" ]; then
    out=$(timeout 20 openssl s_client -proxy "$hp" -connect "$h:443" -servername "$h" </dev/null 2>/dev/null \
          | openssl x509 -noout -issuer -subject 2>/dev/null)
  else
    out=$(timeout 20 openssl s_client -connect "$h:443" -servername "$h" </dev/null 2>/dev/null \
          | openssl x509 -noout -issuer -subject 2>/dev/null)
  fi
  echo "${out:-取不到证书（连接失败或代理不支持 CONNECT）}"
done
