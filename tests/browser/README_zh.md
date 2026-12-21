[English](README.md)

# 工作台浏览器回归

这些测试安装了React工作台组件在一个真正的无头浏览器中.运输使用一个临时的循环服务器,具有合成媒体,传感器行和采集注释.它不加载部署的会议进行民意调查和呈现证据.

在安装DSH构建依赖后从存储库根运行.

在使用Chrome的Ubuntu CI上,将测试运行时间安装在一次性目录中.

```bash
npm install --prefix "$RUNNER_TEMP/benchforge-browser" --no-package-lock react@18.3.1 react-dom@18.3.1 puppeteer-core@23.11.1
export BENCHFORGE_BROWSER_MODULES="$RUNNER_TEMP/benchforge-browser/node_modules"
export BENCHFORGE_BROWSER_EXECUTABLE="$(command -v google-chrome || command -v chromium)"
node tests/browser/build.mjs
node tests/browser/run.mjs
```

对于没有浏览器的图像,请安装`puppeteer@23.11.1`而不是`puppeteer-core@23.11.1`.其安装脚本下载了Chrome.设置浏览器可从`require(process.env.BENCHFORGE_BROWSER_MODULES + '/puppeteer').executablePath()`执行.

现有BenchForge Three.js运行时间可以通过`BENCHFORGE_THREEJS_RUNTIME`使用.默认的反应搜索使用固定的本地带依赖.浏览器进程使用独特的配置文件,并在测试结束时释放.

艺术品是写给 `logs/browser-results.json` 现在 `logs/browser-results.png` 其他 `logs/browser-document.html` 检查失败时,其状态不为零. 声明包括未变的快照,活跃和隐藏的投票,取消查询,实际的视频站的可见性,公开证据声明,相关图像和答案表格, image/video 复试,并对取RGB加上本土注释.
