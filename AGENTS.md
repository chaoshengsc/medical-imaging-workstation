# MUI 医学影像工作站

- 当前阶段与写入归属见[交接](docs/AGENT_SYNC.md)顶部；历史按需定位。相关设计见[架构](docs/ARCHITECTURE.md)、[spacing合同](docs/spacing_contract.md)。同一工作树保持单写者，不重跑已完成推理。
- 产品用于教学/研究，未经临床验证；分割、测量结果不能写成临床诊断。
- 保持患者/病例隔离、DICOM患者空间几何、方向/spacing/完整网格与mask/SEG配对合同；shape相同不替代空间身份核验。
- 患者影像、数据集、研究权重、凭证和忽略产物不得进入Git或外部服务，不覆盖既有研究/验证产物。新下载、训练、GPU与远程操作须对应授权。
- 沿用PySide6/Qt结构、现有环境与测试。新增模型按既有准入流程核来源、空间合同、工程适配及证据卡，不因文档整理更换依赖或模型。
- 实质改动独立审阅；按影响选择回归、GUI与目标形状反例验证，患者隔离、空间合同等对应验证不得省略。阶段结果记回原交接；已获授权的后续工作不重复请示。
- 里程碑私有备份仅按既有授权，将已提交的Git纳管内容同步至 `private-backup` 并核远端refs；它指向 `https://github.com/chaoshengsc/medical-imaging-workstation-private-backup`。公开 `origin` 推送须另行授权；备份不含患者数据、权重、缓存或凭证，整理规则不触发推送。
