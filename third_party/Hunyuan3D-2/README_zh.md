[English](README.md)

[中文阅读](README_zh_cn.md)
[日本語で読む](README_ja_jp.md)

<p align="center">
  <img src="https://github.com/user-attachments/assets/efb402a1-0b09-41e0-a6cb-259d442e76aa">

</p>

<div align="center">
  <a href=https://3d.hunyuan.tencent.com target="_blank"><img src=https://img.shields.io/badge/Official%20Site-333399.svg?logo=homepage height=22px></a>
  <a href=https://huggingface.co/spaces/tencent/Hunyuan3D-2  target="_blank"><img src=https://img.shields.io/badge/%F0%9F%A4%97%20Demo-276cb4.svg height=22px></a>
  <a href=https://huggingface.co/tencent/Hunyuan3D-2 target="_blank"><img src=https://img.shields.io/badge/%F0%9F%A4%97%20Models-d96902.svg height=22px></a>
  <a href=https://3d-models.hunyuan.tencent.com/ target="_blank"><img src= https://img.shields.io/badge/Page-bb8a2e.svg?logo=github height=22px></a>
  <a href=https://discord.gg/dNBrdrGGMa target="_blank"><img src= https://img.shields.io/badge/Discord-white.svg?logo=discord height=22px></a>
  <a href=https://arxiv.org/abs/2501.12202 target="_blank"><img src=https://img.shields.io/badge/Report-b5212f.svg?logo=arxiv height=22px></a>
  <a href=https://x.com/TencentHunyuan target="_blank"><img src=https://img.shields.io/badge/Hunyuan-black.svg?logo=x height=22px></a>
 <a href="#community-resources" target="_blank"><img src=https://img.shields.io/badge/Community-lavender.svg?logo=homeassistantcommunitystore height=22px></a>
</div>

[//]: # (  <a href=# target="_blank"><img src=https://img.shields.io/badge/Report-b5212f.svg?logo=arxiv height=22px></a>)

[//]: # (  <a href=# target="_blank"><img src= https://img.shields.io/badge/Colab-8f2628.svg?logo=googlecolab height=22px></a>)

[//]: # (  <a href="#"><img alt="PyPI - Downloads" src="https://img.shields.io/pypi/v/mulankit?logo=pypi"  height=22px></a>)

<br>

<p align="center">
活出每个人的想象力,
</p>

https://github.com/user-attachments/assets/a2cbc5b8-be22-49d7-b1c3-7aa2b20ba460


## BenchForge 供应商范围

本目录将仅供源源的Hunyuan3D-2几何子集.下面的历史上游README描述了整个项目;可选的纹理生成,UI,模型权重和混合器组件可能需要单独上游检查.支持集成的`UPSTREAM_REVISION`和FastTrellis2部署指南.

## 🔥新闻

- 2025年7月26日: 🤗我们发布了第一个开源,模拟能力,沉浸式的3D世界生成模型, [HunyuanWorld-1.0](https://github.com/Tencent-Hunyuan/HunyuanWorld-1.0)!
- 2025年6月23日: 发布[Hunyuan3D 2.5](https://arxiv.org/abs/2506.16504)]系统技术报告.
- 2025年6月13日: 🤗发布[Hunyuan3D-2.1](https://github.com/Tencent-Hunyuan/Hunyuan3D-2.1),全开源,全新PBR模型,VAE编码器和所有训练代码.
- 2025年4月1日: 🤗 释放turbo油漆模型 [Hunyuan3D-Paint-v2-0-Turbo](https://huggingface.co/tencent/Hunyuan3D-2/tree/main/hunyuan3d-paint-v2-0-turbo),和多视图纹理生成流程,试试它 [这里](examples/fast_texture_gen_multiview.py)!保持关注我们的新纹理生成模型 [RomanTex](https://github.com/oakshy/RomanTex)和PBR材料生成 [MaterialMVP](https://github.com/ZebinHe/MaterialMVP/)]!
- 2025年3月19日: 🤗 发行轮车型 [Hunyuan3D-2-Turbo](https://huggingface.co/tencent/Hunyuan3D-2/), [Hunyuans3D-2mini-TurboZ](https://huggingface.co/tencent/Hunyuan3D-2mini/)和 [FlashVDM](https://github.com/Tencent/FlashVDM).
- 2025年3月18日: 🤗 发布多视图形状模型 [Hunyuan3D-2mv](https://huggingface.co/tencent/Hunyuan3D-2mv)和0.6B
  形状模型 [Hunyuan3D-2mini](https://huggingface.co/tencent/Hunyuan3D-2mini).
- 2025年2月14日: ️ 释放纹理增强模块,请获得高清纹理
  通过 [这里 ](minimal_demo.py) 现在,我们要去.
- 2025年2月3日:
  释放[Hunyuan3D-DiT-v2-0-Fast](https://huggingface.co/tencent/Hunyuan3D-2/tree/main/hunyuan3d-dit-v2-0-fast),我们的
  导向蒸模型可以在半个推断时间内进行,见 [这里 ](minimal_demo.py) 适用于使用.
- 2025年1月27日: ️ 发布Hunyuan3D 2.0的Blender补充程序,查看这里 [ ](#blender-addon) 现在,我们要去.
- 我们感谢社区成员
  创建[Windows安装工具](https://github.com/YanWenKun/Hunyuan3D-2-WinPortable),ComfyUI支持
  与[ComfyUI-Hunyuan3DWrapper](https://github.com/kijai/ComfyUI-Hunyuan3DWrapper)
  和 [ComfyUI-3D-Pack](https://github.com/MrForExample/ComfyUI-3D-Pack)和其他
  这是一个非常棒的 [扩展](#community-resources).
- 2025年1月21日:  在我们的网站上享受令人兴奋的3D生成[Hunyuan3D Studio](https://3d.hunyuan.tencent.com)!
- 2025年1月21日: 🤗 释放推断代码和预训练模型
  子3D 2.0 ](https://huggingface.co/tencent/Hunyuan3D-2) 请试试一试
  通过 [拥抱面孔空间](https://huggingface.co/spaces/tencent/Hunyuan3D-2)和
  我们的官方网站](https://3d.hunyuan.tencent.com)!

> 加入我们的**[Wechat](#)**和**[Discord](https://discord.gg/dNBrdrGGMa)***组,讨论并寻求帮助.

| 微信集团                                     | 东苏                                           | X                                           | 争议                                           |
|--------------------------------------------------|-------------------------------------------------------|---------------------------------------------|---------------------------------------------------|
| <img src="assets/qrcode/wechat.png"  height=140> | <img src="assets/qrcode/xiaohongshu.png"  height=140> | <img src="assets/qrcode/x.png"  height=140> | <img src="assets/qrcode/discord.png"  height=140> |




## 简体中文

我们介绍了Hunyuan3D2.0,一个先进的大规模3D合成系统,
该系统包括两个基础组件:大型形状生成模型 - - Hunyuan3D-DiT,以及大型形状产生模型
质量合成模型 - 洪3D-油漆.
基于可扩展的流动式扩散变压器的形状生成模型,旨在创造出适当的几何
与给定的状态图像相一致,为下游应用奠定了坚实的基础.
质量合成模型,利用强大的几何和扩散前,产生高分辨率和充满活力的
用于生产或手工制作的网格的纹理图.
我们还建立了Hunyuan3D-Studio - - 一个多功能,用户友好的制作平台,
它允许专业和业余用户操纵或甚至动画他们的网格
能有效地实现.
我们系统地评估我们的模型, 显示Hunyuan3D2.0优于之前的最先进模型,
包括开源模型和封闭源模型在几何细节,条件对齐,纹理质量,
e.t.c.



<p align="center">
  <img src="assets/images/system.jpg">
</p>

## ️ **Hunyuan3D 2.0**

### 建筑

湖南3D 2.0 采用两阶段的产能流程,
这种策略有效地脱离形状和结构难度.
质生成,还提供了质生成或手工网的灵活性.

<p align="left">
  <img src="assets/images/arch.jpg">
</p>

### 性能

我们使用其他开源和近源的3D生成方法进行了Hunyuan3D2.0的评估.
数字结果显示,Hunyuan3D 2.0在生成的纹理3D资产质量上超过了所有基线
随着能力的状态.

| 模型                   | ()   | FID_CLIP(⬇) |       | 关键点 () |
|-------------------------|-----------|-------------|-------------|---------------|
| 最好的开源模型1  | 3.591     | 54.639      | 289.287     | 0.787         |
| 最好的近源模型1 | 3.600     | 55.866      | 305.922     | 0.779         |
| 最好的近源模型2 | 3.368     | 49.744      | 294.628     | 0.806         |
| 最好的近源模型3 | 3.218     | 51.574      | 295.691     | 0.799         |
| 湖南3D2.0           | **3.193** | **49.165**  | **282.429** | **0.809**     |

洪3D 2.0 的生成结果:
<p align="left">
  <img src="assets/images/e2e-1.gif"  height=250>
  <img src="assets/images/e2e-2.gif"  height=250>
</p>

## 🎁 模型动物园

它需要6GB的VRAM用于形状生成和16GB用于形状和纹理生成.

湖南3D-2-1系列

| 模型                | 描述                   | 日期       | 尺寸 | 拥抱的脸                                                                             |
|----------------------|-------------------------------|------------|------|-----------------------------------------------------------------------------------------|
| 元3D-DiT-v2-1   | 迷你图像到形状模型     | 2025-06-13 | 3.0B | [下载](https://huggingface.co/tencent/Hunyuan3D-2.1/tree/main/hunyuan3d-dit-v2-1)]   |
| 湖南3D-Paint-v2-1 | 纹理生成模型    | 2025-06-13 | 1.3B | [下载](https://huggingface.co/tencent/Hunyuan3D-2.1/tree/main/hunyuan3d-paintpbr-v2-1)] |

湖南3D-2迷你系列

| 模型                       | 描述                   | 日期       | 尺寸 | 拥抱的脸                                                                                      |
|-----------------------------|-------------------------------|------------|------|--------------------------------------------------------------------------------------------------|
| 元3D-DiT-v2迷你轮 | 蒸的步骤     | 2025-03-19 | 0.6B | [下载](https://huggingface.co/tencent/Hunyuan3D-2mini/tree/main/hunyuan3d-dit-v2-mini-turbo)] |
| 韩国3D-DiT-v2-mini-Fast  | 导航蒸版本 | 2025-03-18 | 0.6B | [下载](https://huggingface.co/tencent/Hunyuan3D-2mini/tree/main/hunyuan3d-dit-v2-mini-fast)]  |
| 元3D-DiT-v2-mini       | 迷你图像到形状模型     | 2025-03-18 | 0.6B | [下载](https://huggingface.co/tencent/Hunyuan3D-2mini/tree/main/hunyuan3d-dit-v2-mini)]       |


洪3D-2mv系列

| 模型                     | 描述                    | 日期       | 尺寸 | 拥抱的脸                                                                                  |
|---------------------------|--------------------------------|------------|------|----------------------------------------------------------------------------------------------|
| 元3D-DiT-v2-mv-Turbo | 蒸的步骤      | 2025-03-19 | 1.1B | [下载](https://huggingface.co/tencent/Hunyuan3D-2mv/tree/main/hunyuan3d-dit-v2-mv-turbo)] |
| 元3D-DiT-v2-mv-Fast  | 导航蒸版本  | 2025-03-18 | 1.1B | [下载](https://huggingface.co/tencent/Hunyuan3D-2mv/tree/main/hunyuan3d-dit-v2-mv-fast)]  |
| 元3D-DiT-v2-mv       | 多视图图像到形状模型 | 2025-03-18 | 1.1B | [下载](https://huggingface.co/tencent/Hunyuan3D-2mv/tree/main/hunyuan3d-dit-v2-mv)]       |

湖南3D-2系列

| 模型                      | 描述                 | 日期       | 尺寸 | 拥抱的脸                                                                               |
|----------------------------|-----------------------------|------------|------|-------------------------------------------------------------------------------------------|
| 元3D-DiT-v2-0-Turbo   | 步骤蒸模型     | 2025-03-19 | 1.1B | [下载](https://huggingface.co/tencent/Hunyuan3D-2/tree/main/hunyuan3d-dit-v2-0-turbo)]   |
| 南3D-DiT-v2-0-快速    | 导向蒸模型 | 2025-02-03 | 1.1B | [下载](https://huggingface.co/tencent/Hunyuan3D-2/tree/main/hunyuan3d-dit-v2-0-fast)]    |
| 元3D-DiT-v2-0         | 图像到形状模型        | 2025-01-21 | 1.1B | [下载](https://huggingface.co/tencent/Hunyuan3D-2/tree/main/hunyuan3d-dit-v2-0)]         |
| 湖南3D-Paint-v2-0       | 纹理生成模型    | 2025-01-21 | 1.3B | [下载](https://huggingface.co/tencent/Hunyuan3D-2/tree/main/hunyuan3d-paint-v2-0)]       |
| 元3D-油漆-v2-0-Turbo | 蒸纹理模型   | 2025-04-01 | 1.3B | [下载](https://huggingface.co/tencent/Hunyuan3D-2/tree/main/hunyuan3d-paint-v2-0-turbo)] |
| 南3D-快乐-v2-0     | 图片 快乐模型         | 2025-01-21 | 1.3B | [下载](https://huggingface.co/tencent/Hunyuan3D-2/tree/main/hunyuan3d-delight-v2-0)]     |

## 🤗 开始使用Hunyuan3D 2.0

支持MacOS, Windows 现在 Linux 您可以通过以下步骤使用Hunyuan3D2.0:

- [代码](#code-usage)
- [广播app](#gradio-app)]
- [API服务器](#api-server)
- [混合物添加](#blender-addon)
- [官方网站](#official-site)

### 安装要求

请通过 [官方](https://pytorch.org/)网站安装 Pytorch. 然后安装其他要求通过

```bash
pip install -r requirements.txt
pip install -e .
# for texture
cd hy3dgen/texgen/custom_rasterizer
python3 setup.py install
cd ../../..
cd hy3dgen/texgen/differentiable_renderer
python3 setup.py install
```

### 代码使用

我们设计了一种类似扩散器的API,以使用我们的形状生成模型 - - Hunyuan3D-DiT
湖南3D画.

您可以通过:

```python
from hy3dgen.shapegen import Hunyuan3DDiTFlowMatchingPipeline

pipeline = Hunyuan3DDiTFlowMatchingPipeline.from_pretrained('tencent/Hunyuan3D-2')
mesh = pipeline(image='assets/demo.png')[0]
```

输出网格是一个[trimesh对象](https://trimesh.org/trimesh.html),你可以保存到glb/obj (或其他
文件的格式

对于**Hunyuan3D-Paint**,请执行以下操作:

```python
from hy3dgen.texgen import Hunyuan3DPaintPipeline
from hy3dgen.shapegen import Hunyuan3DDiTFlowMatchingPipeline

# let's generate a mesh first
pipeline = Hunyuan3DDiTFlowMatchingPipeline.from_pretrained('tencent/Hunyuan3D-2')
mesh = pipeline(image='assets/demo.png')[0]

pipeline = Hunyuan3DPaintPipeline.from_pretrained('tencent/Hunyuan3D-2')
mesh = pipeline(mesh, image='assets/demo.png')
```

请参观[示例](examples)文件,以获得更高级的使用,例如**多视图到3D生成**和*
*文本生成
用于手工网**.

### 广播应用程序

你也可以举办一个 ](https://www.gradio.app/) 在您的计算机上使用:

标准版本

```bash
# Hunyuan3D-2mini
python3 gradio_app.py --model_path tencent/Hunyuan3D-2mini --subfolder hunyuan3d-dit-v2-mini --texgen_model_path tencent/Hunyuan3D-2 --low_vram_mode
# Hunyuan3D-2mv
python3 gradio_app.py --model_path tencent/Hunyuan3D-2mv --subfolder hunyuan3d-dit-v2-mv --texgen_model_path tencent/Hunyuan3D-2 --low_vram_mode
# Hunyuan3D-2
python3 gradio_app.py --model_path tencent/Hunyuan3D-2 --subfolder hunyuan3d-dit-v2-0 --texgen_model_path tencent/Hunyuan3D-2 --low_vram_mode
```

图尔博版本

```bash
# Hunyuan3D-2mini
python3 gradio_app.py --model_path tencent/Hunyuan3D-2mini --subfolder hunyuan3d-dit-v2-mini-turbo --texgen_model_path tencent/Hunyuan3D-2 --low_vram_mode --enable_flashvdm
# Hunyuan3D-2mv
python3 gradio_app.py --model_path tencent/Hunyuan3D-2mv --subfolder hunyuan3d-dit-v2-mv-turbo --texgen_model_path tencent/Hunyuan3D-2 --low_vram_mode --enable_flashvdm
# Hunyuan3D-2
python3 gradio_app.py --model_path tencent/Hunyuan3D-2 --subfolder hunyuan3d-dit-v2-0-turbo --texgen_model_path tencent/Hunyuan3D-2 --low_vram_mode --enable_flashvdm
```

### API服务器

你可以在本地启动一个API服务器,你可以将Image/Text的网页请求发送到3D,
和其他类型.

```bash
python api_server.py --host 0.0.0.0 --port 8080
```

一个示范帖子请求图像到3D没有纹理.

```bash
img_b64_str=$(base64 -i assets/demo.png)
curl -X POST "http://localhost:8080/generate" \
     -H "Content-Type: application/json" \
     -d '{
           "image": "'"$img_b64_str"'",
         }' \
     -o test2.glb
```

### 混合剂添加剂

通过启动API服务器,您还可以直接使用Hunyuan3D 2.0在您的混合器中
我们的 [Blender Addon](blender_addon.py). 请跟随我们的教程安装和使用.

https://github.com/user-attachments/assets/8230bfb5-32b1-4e48-91f4-a977c54a4f3e

### 官方网站

如果您不想自己接待,请不要忘记访问[Hunyuan3D](https://3d.hunyuan.tencent.com)].

## 开源计划

- [x] 引号码
- [x]模型检查点
- [x]技术报告
- [x] 舒适
- [x] 调整
- [ ] 电压RT版本

## 圣经文

如果您发现本库有帮助,请引用我们的报告:

```bibtex
@misc{lai2025hunyuan3d25highfidelity3d,
      title={Hunyuan3D 2.5: Towards High-Fidelity 3D Assets Generation with Ultimate Details},
      author={Tencent Hunyuan3D Team},
      year={2025},
      eprint={2506.16504},
      archivePrefix={arXiv},
      primaryClass={cs.CV},
      url={https://arxiv.org/abs/2506.16504},
}

@misc{hunyuan3d22025tencent,
    title={Hunyuan3D 2.0: Scaling Diffusion Models for High Resolution Textured 3D Assets Generation},
    author={Tencent Hunyuan3D Team},
    year={2025},
    eprint={2501.12202},
    archivePrefix={arXiv},
    primaryClass={cs.CV}
}

@misc{yang2024hunyuan3d,
    title={Hunyuan3D 1.0: A Unified Framework for Text-to-3D and Image-to-3D Generation},
    author={Tencent Hunyuan3D Team},
    year={2024},
    eprint={2411.02293},
    archivePrefix={arXiv},
    primaryClass={cs.CV}
}
```

## 社区资源

感谢社区成员的贡献,这里我们有了Hunyuan3D 2.0的伟大的扩展:

- [ComfyUI-3D-Pack](https://github.com/MrForExample/ComfyUI-3D-Pack)
- 轮 ](https://github.com/kijai/ComfyUI-Hunyuan3DWrapper)
- [Hunyuan3D-2-为窗户](https://github.com/sdbds/Hunyuan3D-2-for-windows)
- 一个子,可以继续运行 Windows 整合包 ](https://github.com/YanWenKun/Hunyuan3D-2-WinPortable)
- 龙3D-2GP ](https://github.com/deepbeepmeep/Hunyuan3D-2GP)
- [缩笔记本](https://github.com/darkon12/Hunyuan3D-2GP_Kaggle)

## 感谢

我们想感谢那些为
子 ](https://github.com/microsoft/TRELLIS) 子,子, ](https://github.com/facebookresearch/dinov2) 稳定扩散 ](https://github.com/Stability-AI/stablediffusion) 的 ](https://github.com/black-forest-labs/flux) 射器 ](https://github.com/huggingface/diffusers) 着脸 ](https://huggingface.co) 现在,我们在做什么? ](https://github.com/wyysf-98/CraftsMan3D) 没有任何
果 ](https://github.com/NeuralCarver/Michelangelo/tree/main) 存储库,为其开放研究和
探索.

## 恒星历史

<a href="https://star-history.com/#Tencent/Hunyuan3D-2&Date">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=Tencent/Hunyuan3D-2&type=Date&theme=dark" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=Tencent/Hunyuan3D-2&type=Date" />
   <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=Tencent/Hunyuan3D-2&type=Date" />
 </picture>
</a>
