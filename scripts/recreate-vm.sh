#!/bin/bash
# 重建 litmus-vm 容器：用固化了 containerd 清理 patch 的 dind3 镜像。
# 卷 litmus-vm-docker 持有内层 /var/lib/docker（10 个镜像），不会被删除。
# 用法：bash scripts/recreate-vm.sh   （会停止并删除旧容器）
set -e
echo "[vm] stop+remove old container"
docker rm -f litmus-vm 2>/dev/null || true
echo "[vm] create from litmus-vm:dind3 (patched entrypoint)"
docker run -d --name litmus-vm \
  -p 2222:22 \
  -v litmus-vm-docker:/var/lib/docker \
  --privileged \
  --security-opt label=disable \
  litmus-vm:dind3
echo "[vm] waiting for inner dockerd + sshd (up to 120s)"
for i in $(seq 1 60); do
  if docker exec litmus-vm sh -c 'docker info >/dev/null 2>&1' 2>/dev/null; then
    echo "[vm] ready at ${i}x2s"
    break
  fi
  sleep 2
done
docker exec litmus-vm sh -c 'docker info >/dev/null 2>&1' 2>/dev/null || { echo "[vm] FAILED — check docker logs litmus-vm" >&2; exit 1; }
echo "[vm] images: $(docker exec litmus-vm docker images -q 2>/dev/null | wc -l)"
