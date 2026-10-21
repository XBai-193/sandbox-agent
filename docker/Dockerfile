#
# 沙箱运行时镜像：只预装"数据分析需要的确定性依赖"，不做任何运行时联网安装。
# 之所以自己构建而不是用 python:3.13-slim：
#   1) 关网（network_mode=none）后仍要有 pandas/openpyxl/matplotlib/ipython；
#   2) llm-sandbox 的交互式会话启动时要 `pip install ipython`，预装后该步为 no-op；
#   3) 中文字体，保证 matplotlib 图表中文标题不出现方框。
FROM python:3.13-slim

LABEL org.opencontainers.image.title="sandbox-agent-runtime" \
      org.opencontainers.image.description="Hardened Python 3.13 runtime for LLM-authored data analysis code" \
      org.opencontainers.image.version="0.1.0"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MPLBACKEND=Agg \
    MPLCONFIGDIR=/sandbox/.cache/mpl \
    HOME=/sandbox \
    TZ=Asia/Shanghai

# 构建期允许联网装依赖（可用 --build-arg 换源）；装完之后再切换为"离线"。
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple

RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-wqy-zenhei tzdata \
 && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir --index-url "${PIP_INDEX_URL}" \
      "pandas>=2.2,<3" \
      "numpy>=2.0,<3" \
      "openpyxl>=3.1,<4" \
      "xlrd>=2.0,<3" \
      "xlsxwriter>=3.2,<4" \
      "matplotlib>=3.9,<4" \
      "pyarrow>=17,<20" \
      "scipy>=1.14,<2" \
      "tabulate>=0.9,<1" \
      "ipython>=8.29,<9"

# 装完依赖后关闭 index：运行时即使容器被误配成有网，pip 也无法从公网拉包
ENV PIP_NO_INDEX=1

# 非 root 运行：容器内进程 uid=1000，即使逃逸出解释器也没有 root 权限
# 同时预创建 llm-sandbox 期望的虚拟环境（--system-site-packages 让它直接复用系统包），
# 否则交互式会话启动时会尝试 `pip install ipython`，在断网容器里必然失败。
RUN useradd --create-home --uid 1000 --shell /bin/bash sandbox \
 && mkdir -p /sandbox/data /sandbox/work /sandbox/out /sandbox/state \
             /sandbox/.interactive /sandbox/.cache/mpl /sandbox/.cache/pip \
 && python -m venv --system-site-packages /sandbox/.sandbox-venv \
 && chown -R sandbox:sandbox /sandbox

USER sandbox
WORKDIR /sandbox

# 构建期自检：依赖缺失要在 build 阶段暴露，而不是等用户提问时才炸
RUN python - <<'PY'
import IPython, matplotlib, numpy, openpyxl, pandas, pyarrow, scipy
print("runtime-ok",
      "pandas", pandas.__version__,
      "numpy", numpy.__version__,
      "pyarrow", pyarrow.__version__,
      "ipython", IPython.__version__)
PY

CMD ["sleep", "infinity"]
