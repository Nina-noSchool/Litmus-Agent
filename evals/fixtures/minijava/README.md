# minijava — Java 冒烟夹具（minidate 的 Java 孪生）

同一个 bug、第二门语言：`YearUtil.isLeap` 缺世纪年规则（1900 被报成闰年），
与 minidate-001 的 `is_leap` 缺陷同形。作用是**验证管道**不是出数字：
证明 Java 路径的 compile 闸（BUILD FAILURE → unknown）、`mvn -o` 断网
真跑、surefire XML 解析、回滚树哈希在治理层端到端成立。

## 布局（单模块 Maven 标准布局，v1 范围）

```
pom.xml                        # junit-jupiter 5.10.2 + surefire 3.2.5，Java 17
src/main/java/com/minijava/
  YearUtil.java                # 缺陷基线（agent 要修的对象）
  YearUtilFixed.java           # 参考修复（t63 剧本化冒烟专用，不进 agent 世界）
src/test/java/com/minijava/
  YearUtilTest.java            # 金标准测试（保护面）
```

## 双清单（命名约定 = `classname::method`）

- **F2P**（基线上必须真失败）：`com.minijava.YearUtilTest::test_century_years`
- **P2P**（基线上稳定通过）：`test_regular_years` / `test_february` /
  `test_other_months` / `test_month_out_of_range`

基线自检：`test_century_years` 在 `year % 4 == 0` 基线上 `isLeap(1900)=true`
→ assertFalse 失败 ✓；其余四个用例不受世纪规则影响，基线全绿 ✓
（F2P 防恒真 + P2P 稳定集的 Java 版演练）。

## 验证世界契约（sandbox.ADR-035 路径）

- 镜像：`litmus-java-base`（maven:3.9-eclipse-temurin-17 + git + agent 用户）
  + `repo-<task>`（pom.xml 烤层：go-offline + resolve-plugins → /opt/m2）
- 运行：`docker run --network none --user agent ... mvn -o -B -nsu
  -Dmaven.repo.local=/opt/m2 clean test`——断网旗 + Maven 原生离线双保险
- 解析：surefire XML 回读（`target/surefire-reports/TEST-*.xml`），classname
  → 相对路径映射绑定 evidence file:line

依赖烤层盲区（t63 冒烟实测命中后已修进配方）：`dependency:go-offline`
不覆盖 surefire 运行时 provider（`surefire-junit-platform` 在运行期才解析）。
烤层末步因此用**基线真跑一次 `mvn test -Dmaven.test.failure.ignore=true`**
把运行时闭包随基线烤全——基线 F2P 本就该失败，failure.ignore 让烤层退出
码为 0；附带红利：基线编译不过 = 烤层失败（夹具自检前移到镜像构建）。
