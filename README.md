# Frame Studio · 分镜工坊

独立部署：`http://192.168.100.228:8790`，服务 `frame-studio.service`。

- 角色、场景、道具：用户提供原始提示词；可选多图参考；本地Qwen或云端GPT图片。
- 分镜：手动创建；文字、多图参考、首帧、尾帧、首尾帧视频。
- 所有引用图片都可从角色、场景、道具、上传图、尾帧中混合选择并调整顺序。
- H3多图参考使用 `<Picture 1>`、`<Picture 2>` 等标签，可由用户自行写入提示词。系统不添加这些标签或改写文本。
- 视频成功后保存视频，自动解码提取实际最后一帧；尾帧可下载或引用，可一键创建以它为首帧的续镜。
- 历史保存提示词原文、SHA-256、模型、参数、图片顺序及每次结果；可载入参数重做。
- 工作空间、文件、SQLite数据库均本地持久化；可导出ZIP。
- AI助手：沿用已有云端凭据，支持GPT-6.1 Sol、GPT-6.1 Terra、GPT-6 Astra、GPT-6 Sol、GPT-6 Luna及GPT-4.1系列（以云端模型列表为准）；可选择思考强度，逐步显示回复、保存连续对话、复制消息并重试失败回复。默认GPT-6.1 Sol＋标准思考。聊天记录包含在工作空间导出中。
- AI助手可启用H3官方格式模板，按纯文字、首帧、尾帧、首尾帧或多参考生成结构化提示词。普通模式默认关闭。模板设置与每条消息一起保存；只在聊天请求启用时作为独立instructions注入，不拼接或修改用户消息，不自动写入分镜或发起生成。模板依据MiniMax官方两套指南整理，页面提供原文链接。
- 独立复制现有云端图片配置。运行不依赖DramaClaw API、网关、数据库或镜像。
- 云端视频：目前原有配置没有视频模型；设置页可添加OpenAI multipart或JSON images视频协议。实际多图能力以供应商支持为准，系统不裁减参考图。

服务器目录：

```
/data/frame-studio/app/           源码
/data/frame-studio/venv/          独立Python环境
/data/frame-studio/data/studio.sqlite3
/data/frame-studio/data/media/    图片、视频、尾帧
/data/frame-studio/data/providers.json  0600，仅服务器可读的模型凭据
```

维护：`sudo systemctl restart frame-studio`、`sudo journalctl -u frame-studio -n 80`。

本地Qwen沿用 `/data/omni/run/select-backend.py` 及共享 `inference.lock`；H3通过已部署的ComfyUI高级节点，沿用现有模型选择与互斥机制。共享后端不属于DramaClaw卸载范围。

本地与云端使用各自的任务队列；本地计算卡串行执行，云端不必等待本地模型切换。只允许取消排队任务。运行中任务继续执行并保存结果。服务意外重启不会自动重发计费请求；进行中的任务会标记中断，并保留已保存的视频及上游任务ID以便核对。本地ComfyUI已提交的任务可能仍继续执行，请核对后手动重试。

部署脚本只在初次安装复制DramaClaw已有云端配置；后续运行与更新不再读取DramaClaw目录。DramaClaw保留供用户评估后另行卸载。

API只面向当前局域网单用户评估环境。跨站写请求被拒绝，不对外配置公网入口。提示词和密钥不写入访问日志，API密钥不返回浏览器。工作空间导出不含密钥。

实现参考：本机已部署的图片桥接协议与H3高级节点接口；未复制DramaClaw的自动提示词改写、项目编排或GUI源代码。
