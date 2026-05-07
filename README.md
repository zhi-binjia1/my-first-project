# 代码审查与重构 Agent

一个基于大模型的自动化代码审查与重构建议工具。  
它可以自动读取 Git 变更内容，对每个变更文件进行分析，识别潜在的 bug、安全问题、性能问题、可维护性问题，并尝试生成可应用的重构 patch 建议。

---

## 项目目标

在日常研发流程中，代码 review 往往存在以下问题：

- 变更文件多，人工审查耗时
- reviewer 容易遗漏边界条件或潜在 bug
- 常见重复问题（命名、风格、空指针、异常处理）反复出现
- 重构建议分散，缺乏统一输出
- 代码 review 结果难以沉淀为结构化知识

本项目通过 **Agent + LLM** 的方式，对 Git diff 和文件内容进行自动分析，输出：

- 结构化审查结果
- 问题严重等级
- 修改建议
- 重构方向
- 可选 patch 文件
- Markdown 审查报告
- JSON 结果文件

---

## 核心能力

- 自动获取 Git 变更文件
- 对每个变更文件进行上下文分析
- 调用大模型进行代码审查
- 识别以下问题类型：
  - 逻辑 bug
  - 安全漏洞
  - 性能问题
  - 可维护性问题
  - 测试缺失
  - 重构机会
- 输出标准化 JSON
- 自动生成 Markdown 审查报告
- 尝试生成 unified diff patch
- 支持 CI / PR 审查场景集成

---

## 适用场景

- 日常开发 PR 审查
- 团队 Code Review 辅助
- 技术债梳理
- 重构前风险扫描
- CI 自动审查
- 对旧代码库做风险排查

---

## 项目结构

```bash
code_review_agent_mvp/
├── code_review_agent.py          # 主程序：读取 Git diff、调用模型、生成报告
├── requirements.txt              # Python 依赖
├── README.md                     # 项目说明
├── .gitignore                    # Git 忽略文件
├── .env.example    