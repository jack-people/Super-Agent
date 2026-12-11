# 变更记录：安装、部署与双仓库同步

日期：2026-12-11

## 一、为什么要改

用户要求下载后方便运行，并要求后续代码变更同时上传私有开发仓库与公共发布仓库。

## 二、怎么改

提供标准 Python wheel 和命令入口，打包 Dashboard 静态资源；新增 Windows/Linux 虚拟环境安装脚本，启动脚本优先复用项目虚拟环境。新增 SQLite 默认部署与可选 PostgreSQL Compose 配置，持久化状态，并为容器增加明确的监听地址参数。更新 AGENTS.md 的双仓库提交与推送要求。

## 三、这次改的依据

原源码可以直接启动，但未提供安装包及部署配置。原静态资源路径依赖源码目录布局。本次需验证干净虚拟环境的 wheel 安装、非源码目录运行、Dashboard 请求、容器启动与持久化，并检查两个仓库的 CI。

本机验证结果 — Windows 与 Linux 安装脚本通过，wheel 安装后可从源码之外提供 Dashboard。SQLite Compose 健康检查、任务提交与重启持久化通过，PostgreSQL Compose 实际部署返回 postgresql。源码回归 121 项，120 项通过，1 项独立 PostgreSQL 集成测试跳过。新增跨平台 wheel 冒烟和 Docker CI 待远端完成。
