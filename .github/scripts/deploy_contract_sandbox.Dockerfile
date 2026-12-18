# deploy/v1 契约测试的隔离容器镜像（deploy_contract.py run --sandbox-image）。被测的部署脚本在这里面跑：
# 只装跑部署脚本要用的 bash、git、python3，不装 ssh 客户端；断网、去掉 capability、只读根文件系统由 docker run 的参数管。
# 基础镜像钉 digest；升级时一起改这一行。镜像自己的 /root 是空的，放开读权限：容器不以 root 跑时（rootful docker 下用
# 宿主机的 uid），探测也能看清 /root/.ssh 确实不存在，而不是没权限看。
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/* \
 && for tool in ssh scp sftp ssh-agent ssh-add; do ! command -v "$tool" || exit 1; done \
 && chmod 755 /root \
 && ! test -e /root/.ssh
