"""口述史阅览室：听读网页与编目服务（Python 3.11 标准库实现）。

模块划分：
- audio.py   确定性生成各版本原声 WAV、内容哈希与声学指纹；
- catalog.py 构建 v1/v2/v3 三版目录、字节束（bundle）与场景世界；
- server.py  编目 HTTP 服务：清单、Range 字节束、场景控制、请求范围日志；
- engine.py  与浏览器同算法的 Python 参考客户端/时间线核验；
- verify_lib.py / scripts/verify.py / scripts/demo.py 核验与演示入口。
"""

__version__ = "1.0.0"
VOLUME_ID = "oral-history-01"
MAX_AUDIO_BYTES_PER_VOLUME = 96 * 1024  # 网页每卷最多保存 96 KiB 音频
