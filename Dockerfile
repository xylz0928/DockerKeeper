# DockerKeeper — 单阶段构建，目标 <90MB（设计文档 §1 体积预算）
# M1 依赖：rsync(M3 用) / openssh-client(ssh+rsync 通道) / dcron(M4 计划) / tzdata
# M4 追加：msmtp（邮件通知）；M5 追加：cifs-utils nfs-utils（容器自连远程挂载）
FROM python:3.12-alpine

RUN apk add --no-cache rsync openssh-client dcron tzdata cifs-utils nfs-utils tar

WORKDIR /app
# 版本号单源：config 接口对外提供当前版本
COPY VERSION .
COPY requirements.txt .
# 分两层：安装失败必须让 build 失败（绝不 || true 吞错）；删 pip 的失败可容忍
RUN pip install --no-cache-dir --no-compile -r requirements.txt
RUN pip uninstall -y pip >/dev/null 2>&1 || true

COPY app ./app
COPY web ./web

ENV DOCKERKEEPER_DATA=/data \
    TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

VOLUME /data
EXPOSE 8080
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port 8080"]
