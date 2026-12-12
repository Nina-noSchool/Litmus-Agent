#!/bin/bash
set -e

# 内层 docker daemon（dind）：工作区在容器自身 ext4 上，
# 内层 bind-mount 的路径对内层 daemon 天然可见，无需路径映射。
# 2026-12-11：蓝屏/异常退出后 containerd 可能僵死残留（dockerd 报
# "containerd is still running pid=N" 后等 15 秒超时），起 dockerd 前先清。
for _ in $(seq 1 5); do
    pkill -9 containerd 2>/dev/null || true
    pkill -9 dockerd 2>/dev/null || true
    sleep 1
    pgrep containerd > /dev/null 2>&1 || break
done
rm -rf /run/containerd/s /var/run/docker.pid 2>/dev/null || true
sleep 1
dockerd > /var/log/dockerd.log 2>&1 &

for _ in $(seq 1 90); do
    if docker info > /dev/null 2>&1; then
        break
    fi
    sleep 1
done

if ! docker info > /dev/null 2>&1; then
    echo "dockerd failed to start" >&2
    tail -50 /var/log/dockerd.log >&2 || true
    exit 1
fi

exec /usr/sbin/sshd -D -e
