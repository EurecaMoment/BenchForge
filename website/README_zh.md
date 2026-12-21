[English](README.md)

# 实体化-BenchForge项目页面

在现代浏览器中打开`index.html`.所有图像,数据和风格都是本地的;不需要构建或安装.从磁盘直接打开时,案例探险器也会工作.

在此文件中运行`python -m http.server 8768`,然后打开`http://localhost:8768/`.

这种版本采用了传统的纸质项目布局:中心标题,作者和关联,资源按,原始概述图,摘要,方法概述,基准示例,互动任务,构建结果和BibTeX.

主要文件链接是https://arxiv.org/abs/2609.13082. 作者名称和联系方式遵循公共 arXiv HTML版本在https://arxiv.org/html/2609.13082v1.

该版本包括:

- 选择了33个离线例子:来自ALFRED,Habitat,LibERO,TartanGround和无人机的6个,加上来自CARLA的3个.每一个包含实际源图像,记录身份证,中文原本,英语显示翻译和参考答案.
- 数据集图标,每个数据集的样本缩写图片,证据图像交换,语言交换,答案揭示和单个JSON记录下载.
- 对于最初的六个验证和修复案例研究,一个独立的可扩展区域.
- 原始主要纸张图1和2以及说明PDDL不一致情况,来自补充表5.
- 记录了两个互动轨迹,选择的任务字段可用JSON.
- 从主要纸张表 7 和 8 中的施工废物,其测量定义和范围.
- 文件链接和选定的示例记录.补充PDF及其下载链接不包括本网站和当前网站档案中.

交互式JSON文件是选定的转录,而不是完整的模拟器恢复或可执行的分数包.页面不会启动现场模拟器.

## 来源编辑

- `index.html`:页面内容和部分布局.
- `assets/site.css` 视觉设计
- `assets/site.js`: dataset/sample 标签, image/language控制,记录下载,维修案例,目标比较和轨迹控制.
- `assets/data/showcase/*.json`:对六个数据集的选定的记录 (每个数据集中有六个,除了CARLA的三个).保留原始问题,选择和答案代码.
- `assets/data/showcase.json`和 `showcase.js`:将JSON和浏览器可载载的副本合并为直接预览文件.
- `assets/images/showcase/`:为网页显示编码的选定的源图像.所需的标签和视觉文本保存.
- `assets/data/cases.json` 来源案例记录.
- `assets/data/cases.js`:用于本地文件预览的相同数据的浏览器可加载副本.在编辑JSON时重新生成此副本.
- `assets/images/*.webp`:原始手稿图像和修复插图.

## GitHub页面部署

文件的内容来自  `website/` 在 `EurecaMoment/BenchForge` 现有 `docs/` 现在 `examples/` 专用页面工作流只会上传 `website/` 现在,我们要去.

项目URL:`https://eurecamoment.github.io/BenchForge/`

同一个源可以通过打开`index.html`进行本地预览.该版本包括公开的作者列表,并不声称匿名托管.HTML和`robots.txt`中搜索引擎排斥是索引偏好,而不是访问控制.
