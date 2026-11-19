# 云端代码修复 Agent

[观看演示视频](https://yeruoxiangchen.github.io/cloud_code_repair/) · [下载 MP4](https://raw.githubusercontent.com/yeruoxiangchen/cloud_code_repair/main/docs/hot100-repair.mp4)

在工作台粘贴有算法错误的 Python 题解，描述失败用例。远端 Runner 领取任务，OpenCode 调用本地 Qwen3.6-27B 修改代码。工作台在干净副本中回放补丁，展示代码差异和测试结果。使用者可以采用并下载该版本。

[![播放代码修复 Agent 的真实操作录像](docs/preview.jpg)](https://yeruoxiangchen.github.io/cloud_code_repair/)

这次使用 LeetCode Hot 100 第 3 题，自编一份滑动窗口左边界会回退的错误实现。输入 `abba` 时原题解返回 3，正确结果为 2。Agent 改动了一行，修复后 6 个既有测试全部通过。另将下载的补丁应用到原始代码，穷举字母表 `abc` 上长度 0 到 6 的全部 1,093 个字符串，与暴力解对照，差异从 354 个降为 0 个。[LeetCode 原题](https://leetcode.com/problems/longest-substring-without-repeating-characters/description/)
