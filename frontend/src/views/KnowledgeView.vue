<template>
  <div :class="['knowledge-page', viewClass]">
    <!-- 索引状态卡片 -->
    <el-card shadow="never" class="status-card">
      <template #header>
        <div class="header-row">
          <h1 class="card-title">知识库管理</h1>
          <div class="header-end">
            <ViewLayoutSwitch v-model="kbView" :options="kbViewOptions" />
            <el-button plain @click="openSearchTest">检索测试</el-button>
            <el-button type="warning" plain :loading="rebuilding" @click="handleRebuild">
              重建索引
            </el-button>
          </div>
        </div>
      </template>

      <div class="status-row">
        <el-tag>索引：{{ status.index_name || '-' }}</el-tag>
        <el-tag type="success">文本块：{{ status.chunk_count ?? '-' }}</el-tag>
        <el-tag type="info">向量条数：{{ status.doc_count ?? '-' }}</el-tag>
        <el-tag v-if="startupStatusState.phase === 'starting'" type="info">
          索引服务启动中，就绪后自动刷新…
        </el-tag>
        <el-tag v-else-if="status.error" type="danger">状态异常：{{ status.error }}</el-tag>
      </div>
      <div class="data-dir">
        数据目录：{{ status.data_dir || '-' }}
        <el-button
          size="small"
          type="primary"
          plain
          class="change-dir-btn"
          @click="openChangeDir"
        >
          更改目录
        </el-button>
      </div>

      <!-- 索引健康：账本指纹 vs 当前目录（增量重建的输入） -->
      <div class="health-row">
        <el-tag :type="health.stale ? 'warning' : 'success'">
          文件 {{ health.current_files ?? '-' }} · 待更新
          {{ (health.added_count || 0) + (health.changed_count || 0) }} · 已删除
          {{ health.missing_count || 0 }}
        </el-tag>
        <span class="health-meta">最近构建：{{ health.last_built_at || '-' }}</span>
        <div class="health-actions">
          <el-button size="small" @click="loadHealth">刷新健康</el-button>
          <el-button
            size="small"
            type="primary"
            plain
            :disabled="!health.stale || health.ingest?.running"
            :loading="refreshingIndex"
            @click="handleRefreshIndex"
          >
            应用增量
          </el-button>
          <el-button size="small" @click="openJobHistory">任务历史</el-button>
          <el-button size="small" @click="openIndexStats">索引分布</el-button>
        </div>
      </div>
      <div v-if="health.error" class="job-row has-error">
        <el-tag type="danger" size="small">索引健康</el-tag>
        <span class="job-meta">{{ health.error }}</span>
        <el-button size="small" @click="loadHealth">重试</el-button>
      </div>
      <div v-if="health.rebuild_reasons?.length" class="job-row has-error">
        <el-tag type="danger" size="small">需重建</el-tag>
        <span class="job-meta">{{ health.rebuild_reasons.join('；') }}</span>
      </div>
      <div v-if="lastJob" class="job-row" :class="{ 'has-error': !!lastJob.error }">
        <el-tag :type="jobTagType" size="small">{{ jobLabel }}</el-tag>
        <span class="job-meta">
          {{ lastJob.kind }} · {{ lastJob.phase || lastJob.status }}
          <template v-if="jobProgressText"> · {{ jobProgressText }}</template>
          <template v-if="lastJob.error"> · {{ lastJob.error }}</template>
        </span>
        <div class="job-actions">
          <el-button
            v-if="canRetryJob"
            size="small"
            type="primary"
            plain
            @click="handleJobRetry"
          >
            重试
          </el-button>
          <el-button
            v-if="lastJob.status === 'running'"
            size="small"
            type="warning"
            plain
            :loading="cancellingJobId === lastJob.id"
            @click="handleCancelJob(lastJob)"
          >
            取消任务
          </el-button>
        </div>
      </div>
      <div v-if="ocrStats.pages || ocrStats.failed || ocrStats.truncated" class="job-row">
        <el-tag type="info" size="small">VLM OCR</el-tag>
        <span class="job-meta">
          新增 {{ ocrStats.pages }} 页 · 失败 {{ ocrStats.failed }} 页
          <template v-if="ocrStats.truncated">
            · {{ ocrStats.truncated }} 个文件受页数上限截断
          </template>
        </span>
      </div>
      <el-collapse v-if="health.stale" class="health-files">
        <el-collapse-item
          v-if="health.added_files?.length"
          :title="`新增/未索引文件（${health.added_count}）`"
          name="added"
        >
          <div v-for="f in health.added_files" :key="f" class="health-file">{{ f }}</div>
        </el-collapse-item>
        <el-collapse-item
          v-if="health.changed_files?.length"
          :title="`内容已变化（${health.changed_count}，待重嵌）`"
          name="changed"
        >
          <div v-for="f in health.changed_files" :key="f" class="health-file">{{ f }}</div>
        </el-collapse-item>
        <el-collapse-item
          v-if="health.missing_files?.length"
          :title="`磁盘已删除（${health.missing_count}，待清理）`"
          name="missing"
        >
          <div v-for="f in health.missing_files" :key="f" class="health-file">{{ f }}</div>
        </el-collapse-item>
      </el-collapse>
    </el-card>

    <!-- 上传区域 -->
    <el-card ref="uploadCardRef" shadow="never" class="upload-card">
      <template #header>
        <div class="header-row">
          <span class="card-title">上传文档</span>
          <el-button link type="primary" size="small" @click="webImportVisible = true">
            导入网页
          </el-button>
        </div>
      </template>
      <el-upload
        ref="uploadRef"
        drag
        multiple
        v-model:file-list="fileList"
        :auto-upload="false"
        accept=".txt,.md,.csv,.doc,.docx,.xlsx,.pdf,.epub"
        :disabled="uploading"
      >
        <el-icon class="el-icon--upload"><UploadFilled /></el-icon>
        <div class="el-upload__text">
          <template v-if="uploading">
            <el-icon class="is-loading"><Loading /></el-icon>
            正在上传（{{ uploadProgress || '准备中...' }}）...
          </template>
          <template v-else>
            拖拽文件到此处，或<em>点击选择</em>
          </template>
        </div>
        <template #tip>
          <div class="el-upload__tip">
            支持 txt / md / csv / doc / docx / xlsx / pdf / epub，上传后增量更新索引在
            <b>后台</b>进行；同名重传会提示把旧文件归档为历史版本，重复内容会给出查重警告
          </div>
          <div v-if="ingesting" class="ingest-hint">
            <el-icon class="is-loading"><Loading /></el-icon>
            <span>
              后台解析索引中{{ ingestPendingText }}——可离开本页，完成后自动刷新列表
            </span>
          </div>
        </template>
      </el-upload>
      <el-button
        type="primary"
        class="upload-button"
        :disabled="uploading || ingesting"
        :loading="uploading || ingesting"
        @click="handleUpload"
      >
        {{ ingesting ? '后台索引中…' : '上传并索引' }}
      </el-button>
    </el-card>

    <!-- 文件列表 -->
    <el-card ref="docsCardRef" shadow="never" class="docs-card">
      <template #header>
        <div class="header-row">
          <span class="card-title">
            已有文档（{{ filteredDocuments.length }}<template v-if="filtersActive">
              / {{ documents.length }}</template
            >）
          </span>
          <div class="header-actions">
            <el-button
              size="small"
              :loading="aiMetaRunning"
              :disabled="ingesting || rebuilding"
              @click="handleAiBackfill"
            >
              {{ aiMetaRunning ? `生成中 ${aiMetaProgress}` : '生成简介与标签' }}
            </el-button>
            <el-button size="small" @click="tagManageVisible = true">标签与分类</el-button>
          </div>
        </div>
      </template>
      <div v-if="docsStale" class="docs-stale-bar" role="status" aria-live="polite">
        <el-tag type="warning" size="small" effect="plain">数据可能已过期</el-tag>
        <span class="docs-stale-text">
          刷新失败，当前显示的是上次同步的数据
          <template v-if="lastSyncedAt"> · 上次同步：{{ formatSyncTime(lastSyncedAt) }}</template>
        </span>
        <el-button size="small" :loading="docsRefreshing" @click="refresh()">
          重试
        </el-button>
      </div>
      <div class="docs-toolbar">
        <el-input
          v-model="docKeyword"
          clearable
          :prefix-icon="Search"
          placeholder="搜索名称 / 标签 / 简介…"
          class="docs-search"
        />
        <el-select
          v-model="categoryFilter"
          clearable
          placeholder="按分类筛选"
          size="small"
          class="category-filter"
        >
          <el-option
            v-for="c in categories"
            :key="c.value"
            :label="`${c.label}（${c.count}）`"
            :value="c.value"
          />
        </el-select>
        <el-select
          v-model="tagFilter"
          multiple
          collapse-tags
          clearable
          filterable
          placeholder="按标签筛选（需全部命中）"
          size="small"
          class="tag-filter"
        >
          <el-option
            v-for="t in tagFacets"
            :key="t.value"
            :label="t.value"
            :value="t.value"
          >
            <span class="tag-option">
              <span>{{ t.value }}</span>
              <span class="tag-option-meta">
                {{ t.count }}<template v-if="t.ai"> · AI</template>
              </span>
            </span>
          </el-option>
        </el-select>
        <el-button v-if="filtersActive" size="small" link @click="clearDocFilters">
          清除筛选
        </el-button>
        <span class="toolbar-spacer"></span>
        <el-button
          size="small"
          type="primary"
          plain
          class="docs-ask-btn"
          :disabled="!filteredDocuments.length"
          @click="askFiltered"
        >
          就筛选出的 {{ filteredDocuments.length }} 篇提问
        </el-button>
      </div>
      <div v-if="selectedDocs.length" class="batch-bar">
        <span class="batch-count">已选 {{ selectedDocs.length }} 篇</span>
        <el-button size="small" @click="openBatchCategory">设置分类</el-button>
        <el-button size="small" @click="openBatchTags('add')">加标签</el-button>
        <el-button size="small" @click="openBatchTags('remove')">移标签</el-button>
        <el-button size="small" :loading="batchAiLoading" @click="handleBatchAi">
          重生成简介
        </el-button>
        <el-button size="small" type="danger" plain @click="openBatchDelete">删除</el-button>
        <el-button size="small" link @click="clearSelection">取消选择</el-button>
      </div>
      <div
        v-if="tableLoading && !documents.length"
        class="docs-skeleton"
        aria-label="加载文档列表"
      >
        <el-skeleton :rows="6" animated />
      </div>
      <el-table
        v-else
        ref="docsTableRef"
        v-loading="tableLoading && documents.length > 0"
        :data="filteredDocuments"
        row-key="relative_path"
        stripe
        @selection-change="onSelectionChange"
      >
        <el-table-column type="selection" width="44" />
        <el-table-column label="文档" :min-width="narrowTable ? 230 : 300">
          <template #default="{ row }">
            <div class="doc-cell">
              <div class="doc-line">
                <span class="doc-name" @click="handlePreview(row)">{{ row.name }}</span>
                <el-tag v-if="row.category" size="small" type="info" effect="plain">
                  {{ row.category }}
                </el-tag>
                <el-tag
                  v-for="tag in docTagList(row)"
                  :key="tag"
                  size="small"
                  effect="plain"
                  class="doc-tag-chip"
                  :title="`按标签筛选：${tag}`"
                  @click.stop="toggleTagFilter(tag)"
                >
                  {{ tag }}
                </el-tag>
              </div>
              <div v-if="docDescription(row)" class="doc-desc">{{ docDescription(row) }}</div>
            </div>
          </template>
        </el-table-column>
        <el-table-column v-if="!narrowTable" prop="size" label="大小" width="100">
          <template #default="{ row }">{{ formatSize(row.size) }}</template>
        </el-table-column>
        <el-table-column v-if="!narrowTable" prop="modified" label="修改时间" width="170" />
        <el-table-column
          label="操作"
          :width="narrowTable ? 180 : 210"
          align="center"
          class-name="ops-cell"
        >
          <template #default="{ row }">
            <el-icon v-if="reparsingPath === row.relative_path" class="is-loading row-busy">
              <Loading />
            </el-icon>
            <el-button type="primary" link @click="handlePreview(row)">预览</el-button>
            <el-button type="primary" link @click="askAboutDoc(row)">问此文档</el-button>
            <el-dropdown trigger="click" @command="(cmd) => handleDocCommand(cmd, row)">
              <el-button link class="more-btn" aria-label="更多操作">
                <el-icon><MoreFilled /></el-icon>
              </el-button>
              <template #dropdown>
                <el-dropdown-menu>
                  <el-dropdown-item command="detail">详情</el-dropdown-item>
                  <el-dropdown-item command="meta">分类与标签…</el-dropdown-item>
                  <el-dropdown-item command="related">相关文档…</el-dropdown-item>
                  <el-dropdown-item command="versions">版本管理…</el-dropdown-item>
                  <el-dropdown-item command="archive">归档为历史版本…</el-dropdown-item>
                  <el-dropdown-item command="rename">重命名…</el-dropdown-item>
                  <el-dropdown-item command="reparse">重新解析</el-dropdown-item>
                  <el-dropdown-item divided command="delete" class="menu-danger">删除</el-dropdown-item>
                </el-dropdown-menu>
              </template>
            </el-dropdown>
          </template>
        </el-table-column>
        <template #empty>
          <div class="docs-empty">
            <el-icon :size="30"><Files /></el-icon>
            <div class="docs-empty-title">
              {{ documents.length ? '当前筛选下没有文档' : '还没有文档' }}
            </div>
            <div class="docs-empty-hint">
              {{
                documents.length
                  ? '换一个分类/标签，或调整关键词后再试。'
                  : '把文件拖到上方上传区，或点击选择文件；上传后会在后台自动解析并建立索引。'
              }}
            </div>
            <el-button
              v-if="documents.length"
              size="small"
              @click="clearDocFilters"
            >
              清空筛选
            </el-button>
            <el-button v-else size="small" type="primary" plain @click="scrollToUpload">
              去上传
            </el-button>
          </div>
        </template>
      </el-table>
    </el-card>

    <!-- 文档详情：简介 / 分类标签 / 文件信息 + 全部次级操作 -->
    <el-drawer
      v-model="docDetailVisible"
      :title="docDetail?.name || '文档详情'"
      size="420px"
      append-to-body
    >
      <div v-if="docDetail" class="doc-detail">
        <div class="detail-actions">
          <el-button type="primary" size="small" @click="handlePreview(docDetail)">预览</el-button>
          <el-button size="small" @click="askAboutDoc(docDetail)">问此文档</el-button>
          <el-button size="small" @click="openMetaEdit(docDetail)">编辑分类</el-button>
          <el-button
            size="small"
            :loading="aiMetaRegenerating === docDetail.relative_path"
            @click="handleRegenerateMeta(docDetail)"
          >
            重新生成简介
          </el-button>
          <el-button size="small" @click="openRelated(docDetail)">相关文档</el-button>
          <el-button size="small" @click="openVersions(docDetail)">版本管理</el-button>
          <el-button size="small" @click="openRename(docDetail)">重命名</el-button>
          <el-button
            size="small"
            :loading="reparsingPath === docDetail.relative_path"
            @click="handleReparse(docDetail)"
          >
            重新解析
          </el-button>
          <el-button type="danger" size="small" plain @click="deleteFromDetail">删除</el-button>
        </div>

        <section class="detail-section">
          <div class="detail-label">简介</div>
          <p v-if="docDescription(docDetail)" class="detail-desc">
            {{ docDescription(docDetail) }}
          </p>
          <p v-else class="detail-desc detail-desc-empty">
            暂无简介。可点「重新生成简介」由模型生成，或在「编辑分类」里手动填写。
          </p>
          <div v-if="docDetail.ai_status" class="detail-ai-note">
            <span v-if="docDetail.ai_status === 'ok'">
              AI 生成{{ docDetail.ai_model ? ` · ${docDetail.ai_model}` : '' }}
            </span>
            <span v-else class="detail-ai-error">
              AI 生成失败：{{ docMeta[docDetail.relative_path]?.ai_error || '可点「重新生成简介」重试' }}
            </span>
          </div>
        </section>

        <section class="detail-section">
          <div class="detail-label">分类与标签</div>
          <div class="detail-chips">
            <el-tag v-if="docDetail.category" size="small" type="info" effect="plain">
              {{ docDetail.category }}
            </el-tag>
            <span v-else class="no-category">未分类</span>
            <el-tag
              v-for="tag in docTagList(docDetail)"
              :key="tag"
              size="small"
              effect="plain"
            >
              {{ tag }}
            </el-tag>
            <span v-if="!docTagList(docDetail).length" class="no-category">无人工标签</span>
          </div>
          <div v-if="docAiTags(docDetail).length" class="detail-chips detail-chips-ai">
            <span class="detail-mini-label">AI 标签</span>
            <el-tag
              v-for="tag in docAiTags(docDetail)"
              :key="tag"
              size="small"
              type="success"
              effect="plain"
            >
              {{ tag }}
            </el-tag>
          </div>
          <div v-if="docDetail.ai_category && !docDetail.category" class="detail-suggest">
            <span class="detail-mini-label">
              AI 建议分类：<b>{{ docDetail.ai_category }}</b>
            </span>
            <el-button size="small" type="success" plain @click="handleAdoptAiCategory(docDetail)">
              采纳
            </el-button>
            <el-button size="small" plain @click="handleIgnoreAiCategory(docDetail)">
              忽略
            </el-button>
          </div>
        </section>

        <section class="detail-section">
          <div class="detail-label">文件信息</div>
          <dl class="detail-meta">
            <dt>路径</dt>
            <dd>{{ docDetail.relative_path }}</dd>
            <dt>大小</dt>
            <dd>{{ formatSize(docDetail.size) }}</dd>
            <dt>修改时间</dt>
            <dd>{{ docDetail.modified }}</dd>
          </dl>
        </section>
      </div>
    </el-drawer>

    <!-- 文档预览：专业查看器（pdf/epub/docx/文本 按格式分发 + 目录 + 位置记忆） -->
    <!-- 文档查看器由 App.vue 统一挂载（跨路由唯一实例） -->

    <!-- 分类编辑对话框 -->
    <el-dialog v-model="metaEditVisible" title="文档分类" width="440px" append-to-body>
      <el-form label-width="60px">
        <el-form-item label="文件">
          <span class="meta-file">{{ metaForm.name }}</span>
        </el-form-item>
        <el-form-item label="分类">
          <el-select
            v-model="metaForm.category"
            filterable
            allow-create
            default-first-option
            clearable
            placeholder="选择已有分类或输入新分类"
            style="width: 100%"
          >
            <el-option
              v-for="c in categoryOptions"
              :key="c.value"
              :label="c.label"
              :value="c.value"
            />
          </el-select>
        </el-form-item>
        <el-form-item v-if="metaForm.ai_category" label="AI 建议">
          <div class="meta-field">
            <div class="tags-row">
              <el-tag size="small" type="success" effect="plain">
                {{ metaForm.ai_category }}
              </el-tag>
              <el-button size="small" @click="metaForm.category = metaForm.ai_category">
                采用
              </el-button>
            </div>
            <div class="meta-hint">
              模型提议的分类；点「采用」填入上方分类，保存后生效。已有分类不会被自动覆盖。
            </div>
          </div>
        </el-form-item>
        <el-form-item label="标签">
          <div class="meta-field">
            <TagListInput
              v-model="metaForm.tags"
              :suggestions="tagVocabulary"
              placeholder="输入后回车添加，可粘贴逗号串"
            />
            <div class="tags-row">
              <el-button
                size="small"
                :loading="tagSuggesting"
                @click="suggestTags"
              >
                智能建议
              </el-button>
            </div>
            <div class="meta-hint">
              标签用于列表筛选与「按标签限定检索范围」；「智能建议」来自 OpenSearch
              significant_text 的显著词，可手动修改。
            </div>
          </div>
        </el-form-item>
        <el-form-item label="简介">
          <el-input
            v-model="metaForm.description"
            type="textarea"
            :rows="3"
            placeholder="可选：文档的一句话简介（AI 生成后可在这里修改）"
          />
        </el-form-item>
        <el-form-item label="备注">
          <el-input
            v-model="metaForm.notes"
            type="textarea"
            :rows="3"
            placeholder="可选：这篇文档是什么、适合什么时候查"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="metaEditVisible = false">取消</el-button>
        <el-button type="primary" :loading="metaSaving" @click="saveMeta">保存</el-button>
      </template>
    </el-dialog>

    <!-- 批量设置分类 -->
    <el-dialog
      v-model="batchCategoryVisible"
      :title="`批量设置分类（已选 ${selectedDocs.length} 篇）`"
      width="440px"
      append-to-body
    >
      <el-form label-width="60px">
        <el-form-item label="分类">
          <el-select
            v-model="batchCategoryValue"
            filterable
            allow-create
            default-first-option
            clearable
            placeholder="选择已有分类或输入新分类"
            style="width: 100%"
          >
            <el-option
              v-for="c in categoryOptions"
              :key="c.value"
              :label="c.label"
              :value="c.value"
            />
          </el-select>
        </el-form-item>
        <div class="dir-hint">留空并确认会把所选文档的分类清空。</div>
      </el-form>
      <template #footer>
        <el-button @click="batchCategoryVisible = false">取消</el-button>
        <el-button type="primary" :loading="batchSaving" @click="saveBatchCategory">
          保存
        </el-button>
      </template>
    </el-dialog>

    <!-- 批量标签 -->
    <el-dialog
      v-model="batchTagVisible"
      :title="`批量标签（已选 ${selectedDocs.length} 篇）`"
      width="480px"
      append-to-body
    >
      <el-form label-width="60px">
        <el-form-item label="操作">
          <el-radio-group v-model="batchTagMode" size="small">
            <el-radio-button value="add">添加</el-radio-button>
            <el-radio-button value="remove">移除</el-radio-button>
            <el-radio-button value="replace">替换为</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="标签">
          <TagListInput
            v-model="batchTagValue"
            :suggestions="batchTagSuggestions"
            placeholder="输入后回车，可粘贴逗号串"
          />
        </el-form-item>
        <div class="dir-hint">
          添加/移除在现有标签上增删；「替换为」会先清空再写入；
          移除不存在的标签会被忽略。
        </div>
      </el-form>
      <template #footer>
        <el-button @click="batchTagVisible = false">取消</el-button>
        <el-button type="primary" :loading="batchSaving" @click="saveBatchTags">
          保存
        </el-button>
      </template>
    </el-dialog>

    <!-- 批量删除 -->
    <el-dialog
      v-model="batchDeleteVisible"
      title="批量删除文档"
      width="460px"
      append-to-body
    >
      <p class="batch-delete-text">
        将删除已选的 {{ selectedDocs.length }} 篇文档及其向量块，此操作不可撤销。
      </p>
      <el-checkbox v-model="batchPurgeVersions">
        同时删除这些文档的历史版本（data_versions/）
      </el-checkbox>
      <template #footer>
        <el-button @click="batchDeleteVisible = false">取消</el-button>
        <el-button type="danger" :loading="batchSaving" @click="saveBatchDelete">
          确认删除
        </el-button>
      </template>
    </el-dialog>

    <!-- 标签与分类管理 -->
    <el-drawer v-model="tagManageVisible" title="标签与分类管理" size="520px" append-to-body>
      <div class="manage-section">
        <div class="manage-title">分类（{{ categoryStats.length }}）</div>
        <div class="manage-list">
          <div v-for="c in categoryStats" :key="c.value" class="manage-row">
            <span class="manage-name">{{ c.label }}</span>
            <span class="manage-count">{{ c.count }} 篇</span>
            <div class="manage-actions">
              <template v-if="c.value !== UNCATEGORIZED">
                <el-button size="small" link type="primary" @click="renameCategory(c)">
                  重命名
                </el-button>
                <el-button size="small" link type="danger" @click="clearCategory(c)">
                  清空
                </el-button>
              </template>
            </div>
          </div>
          <div v-if="!categoryStats.length" class="manage-empty">还没有分类</div>
        </div>
      </div>
      <div class="manage-section">
        <div class="manage-title">标签（{{ tagStats.length }}）</div>
        <div class="manage-list">
          <div v-for="t in tagStats" :key="t.value" class="manage-row">
            <el-tag size="small" effect="plain">{{ t.value }}</el-tag>
            <span class="manage-count">{{ t.count }} 篇</span>
            <div class="manage-actions">
              <el-button size="small" link type="primary" @click="renameTag(t)">
                重命名
              </el-button>
              <el-button size="small" link type="danger" @click="deleteTag(t)">
                删除
              </el-button>
            </div>
          </div>
          <div v-if="!tagStats.length" class="manage-empty">还没有标签</div>
        </div>
      </div>
      <div class="dir-hint">重命名为已有名称即合并；操作立即应用到所有相关文档。</div>
    </el-drawer>

    <!-- 重命名对话框 -->
    <el-dialog v-model="renameVisible" title="重命名文档" width="440px" append-to-body>
      <el-form label-width="70px">
        <el-form-item label="原文件">
          <span class="meta-file">{{ renameForm.oldName }}</span>
        </el-form-item>
        <el-form-item label="新文件名">
          <el-input v-model="renameForm.newName" placeholder="含扩展名，如 示例文档.txt" />
        </el-form-item>
        <div class="dir-hint">
          改名后该书会重新切分并嵌入（可能耗时）；与其他文件重名（含归一化重名）会被拒绝。
        </div>
      </el-form>
      <template #footer>
        <el-button @click="renameVisible = false">取消</el-button>
        <el-button type="primary" :loading="renameSaving" @click="saveRename">确定</el-button>
      </template>
    </el-dialog>

    <!-- 归档为历史版本对话框 -->
    <el-dialog v-model="archiveVisible" title="归档为历史版本" width="500px" append-to-body>
      <el-form label-width="100px">
        <el-form-item label="待归档文档">
          <span class="meta-file">{{ archiveForm.sourceName }}</span>
        </el-form-item>
        <el-form-item label="归属主文档">
          <el-select
            v-model="archiveForm.targetPath"
            filterable
            placeholder="选择当前生效的主文档"
            style="width: 100%"
          >
            <el-option
              v-for="d in archiveTargets"
              :key="d.relative_path"
              :label="d.name"
              :value="d.relative_path"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="版本号">
          <el-input v-model="archiveForm.versionNo" placeholder="如 v1 / 初稿（用户自定）" />
        </el-form-item>
        <el-form-item label="备注">
          <el-input v-model="archiveForm.note" placeholder="可选：这版的说明" />
        </el-form-item>
        <div class="dir-hint">
          归档后该文档将从检索中移除（向量块删除），文件保留在 data_versions/，可随时恢复。
        </div>
      </el-form>
      <template #footer>
        <el-button @click="archiveVisible = false">取消</el-button>
        <el-button type="primary" :loading="archiveSaving" @click="saveArchive">确认归档</el-button>
      </template>
    </el-dialog>

    <!-- 版本管理对话框 -->
    <el-dialog v-model="versionsVisible" title="版本管理" width="680px" append-to-body>
      <div v-if="versionsData.current" class="versions-current">
        当前版本：{{ versionsData.name }}（{{ formatSize(versionsData.current.size) }} ·
        {{ versionsData.current.modified }}）
      </div>
      <el-table v-loading="versionsLoading" :data="versionsData.versions" size="small" empty-text="暂无历史版本">
        <el-table-column prop="version_no" label="版本号" width="100" />
        <el-table-column prop="original_name" label="归档文件" min-width="150" show-overflow-tooltip />
        <el-table-column prop="note" label="备注" min-width="110" show-overflow-tooltip>
          <template #default="{ row }">{{ row.note || '-' }}</template>
        </el-table-column>
        <el-table-column label="大小" width="90">
          <template #default="{ row }">{{ formatSize(row.size) }}</template>
        </el-table-column>
        <el-table-column prop="created_at" label="归档时间" width="150" />
        <el-table-column label="操作" width="120" align="center">
          <template #default="{ row }">
            <el-button type="primary" link @click="openRestore(row)">恢复</el-button>
            <el-button type="danger" link @click="handleDeleteVersion(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
      <template #footer>
        <el-button @click="versionsVisible = false">关闭</el-button>
        <el-button type="primary" plain @click="openArchiveFromVersions">
          归档其他文档为历史版本…
        </el-button>
      </template>
    </el-dialog>

    <!-- 恢复历史版本对话框 -->
    <el-dialog v-model="restoreVisible" title="恢复历史版本" width="460px" append-to-body>
      <el-form label-width="120px">
        <el-form-item label="恢复版本">
          <span class="meta-file">{{ restoreForm.versionNo }}</span>
        </el-form-item>
        <el-form-item label="当前版本归档为">
          <el-input v-model="restoreForm.newVersionNo" placeholder="为被替换的当前版本指定版本号" />
        </el-form-item>
        <el-form-item label="备注">
          <el-input v-model="restoreForm.note" placeholder="可选" />
        </el-form-item>
        <div class="dir-hint">
          恢复后该版本重新切分嵌入（可能耗时）；当前版本自动归档为上面指定的版本号。
        </div>
      </el-form>
      <template #footer>
        <el-button @click="restoreVisible = false">取消</el-button>
        <el-button type="primary" :loading="restoreSaving" @click="saveRestore">恢复</el-button>
      </template>
    </el-dialog>

    <!-- 上传查重确认对话框 -->
    <el-dialog
      v-model="uploadConflictVisible"
      title="重复检测提示"
      width="540px"
      append-to-body
      :close-on-click-modal="false"
      @close="onConflictDialogClose"
    >
      <div class="conflict-file">文件：{{ uploadConflictForm.fileName }}</div>
      <div v-for="(c, i) in uploadConflictForm.conflicts" :key="i" class="conflict-item">
        <el-tag :type="conflictTagType(c.kind)" size="small">{{ conflictTagText(c.kind) }}</el-tag>
        <span class="conflict-msg">{{ c.message }}</span>
      </div>
      <template v-if="uploadConflictForm.wouldReplace">
        <el-divider />
        <el-form label-width="110px">
          <el-form-item label="旧版本归档为">
            <el-input v-model="uploadConflictForm.versionNo" placeholder="如 v1" />
          </el-form-item>
          <el-form-item label="备注">
            <el-input v-model="uploadConflictForm.note" placeholder="可选：本次更新说明" />
          </el-form-item>
        </el-form>
        <div class="dir-hint">
          确认后旧文件归档为历史版本（可在「版本管理」里恢复），新文件写入并重建索引。
        </div>
      </template>
      <template #footer>
        <el-button @click="resolveUploadConflict(null)">跳过此文件</el-button>
        <el-button type="primary" @click="resolveUploadConflict(true)">仍要上传</el-button>
      </template>
    </el-dialog>

    <!-- 网页剪藏对话框 -->
    <el-dialog
      v-model="webImportVisible"
      title="导入网页"
      width="560px"
      append-to-body
      @closed="resetWebImportForm"
    >
      <el-tabs v-model="webImportMode" @tab-change="handleWebImportTabChange">
        <el-tab-pane label="网址" name="url">
          <el-form label-width="72px" @submit.prevent>
            <el-form-item label="网址">
              <el-input
                v-model="webImportForm.url"
                placeholder="https://..."
                clearable
                @keyup.enter="handleWebImport"
              />
            </el-form-item>
            <el-form-item label="标题">
              <el-input v-model="webImportForm.title" placeholder="可选：不填则用网页标题" />
            </el-form-item>
          </el-form>
          <div class="web-import-hint">
            由后端抓取正文并转成 Markdown（来源与抓取时间写在正文开头）；
            同一网址再次导入且内容有变化时，旧版本自动归档为历史版本。
          </div>
        </el-tab-pane>

        <el-tab-pane label="粘贴网页" name="html">
          <div ref="webPasteZoneRef" class="web-paste-zone" tabindex="0" @paste.prevent="handleWebPaste">
            <template v-if="webImportForm.captured">
              <div class="web-paste-count">
                已捕获 {{ webImportForm.captured }} 字符（{{
                  webImportForm.html ? 'HTML' : '纯文本'
                }}）
              </div>
              <el-button link type="primary" size="small" @click.stop="clearWebPaste">
                清空重贴
              </el-button>
            </template>
            <template v-else>
              <div>在网页上 Ctrl+A 或划选后复制，点这里按 Ctrl+V</div>
              <div class="web-paste-sub">
                适合登录后才能看、JS 渲染、服务端抓取被反爬拦截的页面
              </div>
            </template>
          </div>
          <el-form label-width="72px" class="web-paste-meta" @submit.prevent>
            <el-form-item label="网址">
              <el-input
                v-model="webImportForm.url"
                placeholder="可选：留空则用页面里的 canonical / og:url"
                clearable
              />
            </el-form-item>
            <el-form-item label="标题">
              <el-input v-model="webImportForm.title" placeholder="可选：不填则用页面标题" />
            </el-form-item>
          </el-form>
          <div class="web-import-hint">
            直接使用浏览器里已渲染的内容，不经过服务端抓取；只保存提取后的 Markdown。
          </div>
        </el-tab-pane>
      </el-tabs>
      <template #footer>
        <el-button @click="webImportVisible = false">取消</el-button>
        <el-button type="primary" :loading="webImporting" @click="handleWebImport">
          导入并索引
        </el-button>
      </template>
    </el-dialog>

    <!-- 更改数据目录对话框 -->
    <el-dialog v-model="changeDirVisible" title="更改知识库目录" width="480px" append-to-body>
      <el-form label-width="70px">
        <el-form-item label="当前目录">
          <span class="meta-file">{{ status.data_dir || '-' }}</span>
        </el-form-item>
        <el-form-item label="新目录">
          <DirPicker
            v-model="changeDirForm.path"
            placeholder="选择或输入绝对路径，如 D:\AI\my_docs；不存在会自动创建"
          />
        </el-form-item>
        <div class="dir-hint">
          切换后旧索引仍指向原目录，需要点击「重建索引」让新目录的文档生效。
        </div>
      </el-form>
      <template #footer>
        <el-button @click="changeDirVisible = false">取消</el-button>
        <el-button type="primary" :loading="changeDirSaving" @click="saveChangeDir">
          切换目录
        </el-button>
      </template>
    </el-dialog>
    <!-- 索引任务历史 -->
    <el-drawer
      v-model="jobHistoryVisible"
      title="索引任务历史"
      size="560px"
      append-to-body
      @open="loadJobHistory"
      @closed="stopJobHistoryPolling"
    >
      <div class="job-history-head">
        <span>最近 {{ jobHistory.length }} 条任务</span>
        <div class="job-history-actions">
          <el-button size="small" :loading="jobHistoryLoading" @click="loadJobHistory">刷新</el-button>
          <el-button
            size="small"
            type="danger"
            plain
            :loading="clearingJobs"
            :disabled="!hasFinishedJobs"
            @click="handleClearJobs"
          >
            清理已结束
          </el-button>
        </div>
      </div>
      <el-table :data="jobHistory" size="small" empty-text="暂无任务记录">
        <el-table-column label="任务" min-width="150">
          <template #default="{ row }">
            <div class="job-history-kind">{{ jobKindLabel(row.kind) }}</div>
            <div class="job-history-sub">{{ row.note || row.id }}</div>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="92">
          <template #default="{ row }">
            <el-tag :type="jobStatusTag(jobDisplayStatus(row))" size="small">
              {{ jobStatusLabel(jobDisplayStatus(row)) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="进度 / 错误" min-width="180">
          <template #default="{ row }">
            <div>{{ formatJobProgress(row) || '-' }}</div>
            <div v-if="row.error" class="job-history-error">{{ row.error }}</div>
          </template>
        </el-table-column>
        <el-table-column label="开始 / 耗时" width="150">
          <template #default="{ row }">
            <div>{{ row.started_at || '-' }}</div>
            <div class="job-history-sub">{{ jobDuration(row) }}</div>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="120">
          <template #default="{ row }">
            <el-button
              v-if="row.status === 'running'"
              size="small"
              type="warning"
              plain
              :loading="cancellingJobId === row.id"
              @click="handleCancelJob(row)"
            >
              取消
            </el-button>
            <el-button
              v-else
              size="small"
              type="danger"
              link
              :loading="deletingJobId === row.id"
              @click="handleDeleteJob(row)"
            >
              删除
            </el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-drawer>

    <!-- 相关文档（OpenSearch more_like_this） -->
    <el-drawer
      v-model="relatedVisible"
      :title="relatedTitle"
      size="560px"
      append-to-body
    >
      <div v-if="relatedLoading" class="related-loading">正在查找相关文档…</div>
      <el-empty
        v-else-if="!relatedItems.length"
        description="没有找到相关文档（可能该文档尚未建索引）"
      />
      <div v-else class="related-list">
        <div
          v-for="(item, i) in relatedItems"
          :key="item.relative_path || i"
          class="related-item"
        >
          <div class="related-head">
            <el-tag size="small" type="primary">#{{ i + 1 }}</el-tag>
            <span class="related-name" @click="previewRelated(item)">
              {{ item.name || item.relative_path }}
            </span>
            <span class="related-score">
              相似度 {{ Number(item.score ?? 0).toFixed(4) }}
            </span>
            <el-tag v-if="item.page != null" size="small" type="info" effect="plain">
              第 {{ item.page }} 页
            </el-tag>
          </div>
          <div class="related-snippet">{{ item.snippet }}</div>
          <div class="related-actions">
            <el-button size="small" type="primary" link @click="previewRelated(item)">
              预览
            </el-button>
            <el-button size="small" type="primary" link @click="askAboutDoc(item)">
              问此文档
            </el-button>
          </div>
        </div>
      </div>
    </el-drawer>

    <!-- 索引分布（OpenSearch 聚合） -->
    <el-drawer v-model="statsVisible" title="索引分布" size="620px" append-to-body>
      <div v-if="statsLoading" class="related-loading">正在读取索引聚合…</div>
      <template v-else>
        <div class="stats-head">文本块总数：{{ statsData.doc_count ?? '-' }}</div>
        <el-table :data="statsData.by_path" size="small" empty-text="暂无数据">
          <el-table-column label="文档" min-width="280">
            <template #default="{ row }">{{ row.relative_path || '（未知）' }}</template>
          </el-table-column>
          <el-table-column prop="chunks" label="块数" width="90" />
          <el-table-column label="最大页码" width="100">
            <template #default="{ row }">{{ row.max_page ?? '-' }}</template>
          </el-table-column>
        </el-table>
        <div class="stats-sub">解析后端分布</div>
        <div class="stats-backends">
          <el-tag
            v-for="item in statsData.by_parse_backend"
            :key="item.backend || 'unknown'"
            size="small"
            type="info"
          >
            {{ item.backend || '未知' }}：{{ item.chunks }}
          </el-tag>
        </div>
      </template>
    </el-drawer>

    <!-- 检索测试：只读检索，不经过生成模型 -->
    <el-drawer
      v-model="searchVisible"
      title="检索测试"
      size="640px"
      append-to-body
    >
      <div class="search-scope-row">
        <el-radio-group v-model="searchScope" size="small">
          <el-radio-button value="all">全部文档</el-radio-button>
          <el-radio-button value="filtered" :disabled="!filteredDocuments.length">
            当前筛选（{{ filteredDocuments.length }} 篇）
          </el-radio-button>
        </el-radio-group>
        <span v-if="searchScope === 'filtered'" class="search-scope-tip">
          {{ filterScopeLabel }}
        </span>
      </div>
      <div class="search-test-bar">
        <el-input
          v-model="searchQuestion"
          placeholder="输入问题，查看命中的父块与来源"
          clearable
          @keyup.enter="runSearchTest"
        />
        <el-button type="primary" :loading="searchLoading" @click="runSearchTest">
          检索
        </el-button>
      </div>
      <div class="search-test-hint">
        只走检索管道（查询扩展 → kNN/BM25 → RRF → 精排），不调用生成模型、不产生对话；
        可先按分类/标签筛选文档，再在结果范围内检索。
      </div>
      <div v-if="searchResults.length" class="search-test-results">
        <div v-for="(r, i) in searchResults" :key="i" class="search-result">
          <div class="search-result-head">
            <el-tag size="small" type="primary">#{{ i + 1 }}</el-tag>
            <span class="search-result-source">{{ r.relative_path || r.source || '未知来源' }}</span>
            <el-tag v-if="r.page != null" size="small" type="info" effect="plain">
              第 {{ r.page }} 页
            </el-tag>
            <el-tag
              v-else-if="r.pages?.length"
              size="small"
              type="info"
              effect="plain"
            >
              {{ r.pages[0] }}–{{ r.pages[r.pages.length - 1] }} 页
            </el-tag>
            <span class="provider-flex"></span>
            <span class="search-result-score">
              分数 {{ Number(r.score ?? 0).toFixed(4) }}
            </span>
          </div>
          <div
            v-if="r.highlight?.length"
            class="search-result-text search-result-highlight"
          >
            <template v-for="(frag, fi) in r.highlight" :key="fi">
              <span v-if="fi" class="highlight-gap"> … </span>
              <template
                v-for="(seg, si) in parseHighlight(frag)"
                :key="`${fi}-${si}`"
              >
                <mark v-if="seg.hit">{{ seg.text }}</mark>
                <span v-else>{{ seg.text }}</span>
              </template>
            </template>
          </div>
          <div v-else class="search-result-text">{{ r.content }}</div>
        </div>
      </div>
      <div v-else-if="searchRan && !searchLoading" class="search-test-empty">
        没有命中。请确认索引已建好、嵌入模型可用，或换一种更具体的问法。
      </div>
    </el-drawer>
  </div>
</template>

<script setup>
import { computed, inject, nextTick, onActivated, onBeforeUnmount, onMounted, ref, watch } from 'vue'

defineOptions({ name: 'KnowledgeView' })

// 上次成功加载时间（初始视为刚加载，避免首次 onActivated 重复拉取）
let lastLoadedAt = Date.now()
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import { useRouter } from 'vue-router'
import {
  UploadFilled,
  Loading,
  Grid,
  Files,
  List,
  MoreFilled,
  Search,
} from '@element-plus/icons-vue'
import ViewLayoutSwitch from '../components/ViewLayoutSwitch.vue'
import TagListInput from '../components/TagListInput.vue'
import { usePageLayout } from '../composables/usePageLayout'
import { usePersistedRef } from '../composables/usePersistedState'
import { seedChat } from '../composables/useChatSeed'
import { startupStatusState } from '../composables/useStartupStatus'
import DirPicker from '../components/DirPicker.vue'
import { parseHighlight } from '../utils/highlight.js'
import {
  UNCATEGORIZED,
  buildFacets,
  collectCategoryStats,
  collectTagStats,
  documentDescription,
  documentTags,
  filterDocuments,
  parseTagList,
} from '../utils/kbFilters.js'
import {
  adoptAiCategory,
  archiveDocumentVersion,
  backfillAiMeta,
  cancelIndexJob,
  clearIndexJobs,
  deleteDocument,
  deleteDocumentVersion,
  deleteIndexJob,
  getAiMetaStatus,
  getIndexHealth,
  getIndexStats,
  getIndexStatus,
  getDocumentMeta,
  getRelatedDocuments,
  getTagSuggestions,
  ignoreAiCategory,
  importWebHtml,
  importWebPage,
  listDocuments,
  listDocumentVersions,
  listIndexJobs,
  rebuildIndex,
  refreshIndex,
  regenerateAiMeta,
  renameDocument,
  reparseIndex,
  restoreDocumentVersion,
  saveDocumentMeta,
  saveDocumentMetaBatch,
  searchIndex,
  setDataDir,
  uploadDocuments,
} from '../api'

const router = useRouter()

// 页面布局变体（卡片 / 双栏 / 紧凑），差异见 styles/view-variants.css
const kbViewOptions = [
  { value: 'cards', label: '卡片', icon: Grid, hint: '卡片：状态 + 上传/文档顺序纵向排布' },
  { value: 'split', label: '双栏', icon: Files, hint: '双栏：左侧状态常驻，右侧文档与上传' },
  { value: 'dense', label: '紧凑', icon: List, hint: '紧凑：压缩内边距与标签，一屏看更多' },
]
const { variant: kbView, viewClass } = usePageLayout('rag_kb_view', kbViewOptions, 'cards')

// 文档列表本地缓存：刷新时先用上次快照秒开（搜索/筛选立即可用），再后台静默拉取最新数据
const DOCS_CACHE_KEY = 'rag_kb_docs_cache_v1'
const DOCS_CACHE_MAX_CHARS = 1_500_000

function readDocsCache() {
  try {
    const raw = localStorage.getItem(DOCS_CACHE_KEY)
    if (!raw) return null
    const data = JSON.parse(raw)
    if (!data || !Array.isArray(data.documents)) return null
    return data
  } catch {
    return null
  }
}

const docsCache = readDocsCache()
const documents = ref(docsCache?.documents || [])
const status = ref(docsCache?.status || {})
const health = ref(docsCache?.health || {})
const cacheHydrated = !!docsCache
// 缓存秒开后若刷新失败：不能继续把旧快照当最新展示（显示「数据可能已过期 + 上次同步时间 + 重试」）
const lastSyncedAt = ref(Number(docsCache?.savedAt) || 0)
const docsStale = ref(false)
const docsRefreshing = ref(false)
const refreshingIndex = ref(false)
const uploading = ref(false)
const ingesting = ref(false) // 后台增量索引进行中（上传/改名/恢复触发）
const rebuilding = ref(false)
const tableLoading = ref(false)
const uploadRef = ref(null)
const uploadCardRef = ref(null)
const docsCardRef = ref(null)
const fileList = ref([])

// 文档卡较窄（含双栏视图）：隐藏标签/大小/时间列，操作列收窄换行
const narrowTable = ref(false)
let docsResizeObserver = null

// 单文件重解析（同步接口，大文件可能耗时，逐行 loading）
const reparsingPath = ref('')

// 文档 AI 元数据（简介/标签/分类）：生成进度、批量补全与单篇重生成
const aiMetaState = ref({
  running: false,
  total: 0,
  done: 0,
  failed: 0,
  current: '',
  error: null,
})
const aiMetaRegenerating = ref('')
let aiMetaPollTimer = null
const aiMetaRunning = computed(() => aiMetaState.value.running === true)
const aiMetaProgress = computed(() => {
  const state = aiMetaState.value
  const failed = Number(state.failed || 0)
  return `${Number(state.done || 0)}/${Number(state.total || 0)}${
    failed ? `（失败 ${failed}）` : ''
  }`
})

// 检索测试（只读检索管道）；输入与范围跨刷新保留
const searchVisible = ref(false)
const searchQuestion = usePersistedRef('rag_kb_search_question', '')
const searchLoading = ref(false)
const searchRan = ref(false)
const searchResults = ref([])
const searchScope = usePersistedRef('rag_kb_search_scope', 'all') // all | filtered（先筛选分类/标签，再在范围内检索）

// 文档筛选：关键词 + 分类 + 标签（AND），均为客户端过滤（列表本来就全量返回）；
// 条件跨刷新保留，刷新后自动还原筛选结果
const docKeyword = usePersistedRef('rag_kb_filter_keyword', '')
const categoryFilter = usePersistedRef('rag_kb_filter_category', '')
const tagFilter = usePersistedRef('rag_kb_filter_tags', [])

// 多选与批量操作
const docsTableRef = ref(null)
const selectedDocs = ref([])
const batchSaving = ref(false)
const batchCategoryVisible = ref(false)
const batchCategoryValue = ref('')
const batchTagVisible = ref(false)
const batchTagMode = ref('add') // add | remove | replace
const batchTagValue = ref('')
const batchDeleteVisible = ref(false)
const batchPurgeVersions = ref(false)
const batchAiLoading = ref(false)

// 标签与分类管理
const tagManageVisible = ref(false)

// 文档预览（公共查看器）
const docViewerApi = inject('docViewerApi', null)

// 分类编辑
const metaEditVisible = ref(false)
const metaSaving = ref(false)
const metaForm = ref({
  relative_path: '',
  name: '',
  category: '',
  tags: '',
  notes: '',
  description: '',
  ai_category: '',
})
const tagSuggesting = ref(false)

// 文档元数据缓存（notes 等）：列表描述行与详情抽屉直接读，避免逐行请求
const docMeta = ref(docsCache?.meta || {})

// 文档详情抽屉
const docDetailVisible = ref(false)
const docDetail = ref(null)

// 相关文档（OpenSearch more_like_this）
const relatedVisible = ref(false)
const relatedLoading = ref(false)
const relatedItems = ref([])
const relatedSource = ref('')
const relatedTitle = computed(() =>
  relatedSource.value ? `相关文档 · ${relatedSource.value}` : '相关文档',
)

// 索引分布（OpenSearch 聚合）
const statsVisible = ref(false)
const statsLoading = ref(false)
const statsData = ref({ doc_count: 0, by_path: [], by_parse_backend: [] })

// 更改数据目录
const changeDirVisible = ref(false)
const changeDirSaving = ref(false)
const changeDirForm = ref({ path: '' })

// 上传进度文案（逐文件）
const uploadProgress = ref('')

// 网页剪藏（URL 抓取 / 浏览器粘贴）
const webImportVisible = ref(false)
const webImporting = ref(false)
const webImportMode = ref('url') // url=后端抓取 | html=浏览器粘贴
const webImportForm = ref({ url: '', title: '', html: '', text: '', captured: 0 })
const webPasteZoneRef = ref(null)

// 重命名
const renameVisible = ref(false)
const renameSaving = ref(false)
const renameForm = ref({ relativePath: '', oldName: '', newName: '' })

// 归档为历史版本
const archiveVisible = ref(false)
const archiveSaving = ref(false)
const archiveForm = ref({ sourcePath: '', sourceName: '', targetPath: '', versionNo: 'v1', note: '' })
const archiveTargets = computed(() =>
  documents.value.filter((d) => d.relative_path !== archiveForm.value.sourcePath),
)

// 版本管理
const versionsVisible = ref(false)
const versionsLoading = ref(false)
const versionsData = ref({
  doc_relative_path: '',
  name: '',
  current: null,
  suggested_version_no: 'v1',
  versions: [],
})

// 恢复历史版本
const restoreVisible = ref(false)
const restoreSaving = ref(false)
const restoreForm = ref({ versionId: null, versionNo: '', newVersionNo: 'v1', note: '' })

// 上传查重确认
const uploadConflictVisible = ref(false)
const uploadConflictForm = ref({
  fileName: '',
  conflicts: [],
  wouldReplace: false,
  versionNo: 'v1',
  note: '',
})
let uploadConflictResolver = null

const filtersActive = computed(
  () => !!(docKeyword.value.trim() || categoryFilter.value || tagFilter.value.length),
)

const filteredDocuments = computed(() =>
  filterDocuments(documents.value, {
    keyword: docKeyword.value,
    category: categoryFilter.value,
    tags: tagFilter.value,
    metas: docMeta.value,
  }),
)

// 分面：分类计数按「关键词+标签」算，标签计数按「关键词+分类」算
const facets = computed(() =>
  buildFacets(documents.value, {
    keyword: docKeyword.value,
    category: categoryFilter.value,
    tags: tagFilter.value,
    metas: docMeta.value,
  }),
)
const categories = computed(() => facets.value.categories)
const tagFacets = computed(() => facets.value.tags)
const categoryOptions = computed(() =>
  categories.value.filter((c) => c.value !== UNCATEGORIZED),
)

// 全库统计（标签/分类管理、批量标签建议）
const categoryStats = computed(() =>
  collectCategoryStats(documents.value, docMeta.value),
)
const tagStats = computed(() => collectTagStats(documents.value, docMeta.value))
const tagVocabulary = computed(() => tagStats.value.map((t) => t.value))

const batchTagSuggestions = computed(() => {
  if (batchTagMode.value !== 'remove') return tagVocabulary.value
  // 移除模式优先提示所选文档里实际存在的标签
  return collectTagStats(selectedDocs.value, docMeta.value).map((t) => t.value)
})

/** 当前筛选范围的展示名（范围检索 / 带去对话） */
const filterScopeLabel = computed(() => {
  const parts = []
  if (categoryFilter.value) {
    parts.push(
      `分类：${categoryFilter.value === UNCATEGORIZED ? '未分类' : categoryFilter.value}`,
    )
  }
  if (tagFilter.value.length) parts.push(`标签：${tagFilter.value.join('、')}`)
  const keyword = docKeyword.value.trim()
  if (keyword) parts.push(`关键词：${keyword}`)
  return `${parts.join(' · ') || '筛选结果'}（${filteredDocuments.value.length} 篇）`
})

function formatSize(size) {
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / 1024 / 1024).toFixed(1)} MB`
}

/** 带着文档范围跳到对话页：ChatView 读取 query 后会把范围写进输入区 */
function askAboutDoc(row) {
  router.push({
    path: '/',
    query: { scope_doc: row.relative_path, scope_label: row.name },
  })
}

/** 列表与详情共用的一句话简介：AI description 优先，其次人工备注 */
function docDescription(row) {
  return documentDescription(row, docMeta.value?.[row.relative_path])
}

/** 人工标签 */
function docTagList(row) {
  return documentTags(row, docMeta.value?.[row.relative_path])
}

/** AI 生成的标签（与人工标签分开展示） */
function docAiTags(row) {
  const raw = row.auto_tags || docMeta.value?.[row.relative_path]?.auto_tags || ''
  return String(raw)
    .split(/[,，]/)
    .map((tag) => tag.trim())
    .filter(Boolean)
}

function openDocDetail(row) {
  docDetail.value = row
  docDetailVisible.value = true
}

/** 操作列「⋯」菜单：详情 + 全部次级操作 */
function handleDocCommand(cmd, row) {
  const handlers = {
    detail: openDocDetail,
    meta: openMetaEdit,
    related: openRelated,
    versions: openVersions,
    archive: openArchive,
    rename: openRename,
    reparse: handleReparse,
    delete: handleDelete,
  }
  handlers[cmd]?.(row)
}

/** 详情抽屉里的删除：确认删除后关闭抽屉（用户取消则保持打开） */
async function deleteFromDetail() {
  const row = docDetail.value
  if (!row) return
  await handleDelete(row)
  if (!documents.value.some((d) => d.relative_path === row.relative_path)) {
    docDetailVisible.value = false
  }
}

// ---------------- 筛选 / 批量管理 ----------------

function onSelectionChange(rows) {
  selectedDocs.value = Array.isArray(rows) ? rows : []
}

function clearSelection() {
  docsTableRef.value?.clearSelection()
  selectedDocs.value = []
}

// 筛选条件变化会隐藏部分行：清空勾选，避免批量操作误伤看不见的文档
watch(
  [docKeyword, categoryFilter, () => tagFilter.value.join('\u0001')],
  () => {
    if (selectedDocs.value.length) clearSelection()
  },
)

function formatSyncTime(ts) {
  if (!ts) return '未知'
  const d = new Date(ts)
  const pad = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

/** 行内标签点击：切换标签筛选 */
function toggleTagFilter(tag) {
  const idx = tagFilter.value.indexOf(tag)
  if (idx >= 0) tagFilter.value.splice(idx, 1)
  else tagFilter.value.push(tag)
}

function clearDocFilters() {
  docKeyword.value = ''
  categoryFilter.value = ''
  tagFilter.value = []
}

/** 批量接口返回：同步元数据缓存、提示并刷新列表 */
function applyBatchResult(result, message) {
  batchCategoryVisible.value = false
  batchTagVisible.value = false
  if (result?.metas) docMeta.value = result.metas
  const skipped = result?.skipped?.length ? `，跳过 ${result.skipped.length} 篇` : ''
  ElMessage.success(`${message}（${result?.updated ?? 0} 篇${skipped}）`)
  clearSelection()
  refresh({ silent: true })
}

function openBatchCategory() {
  if (!selectedDocs.value.length) return
  batchCategoryValue.value = ''
  batchCategoryVisible.value = true
}

async function saveBatchCategory() {
  batchSaving.value = true
  try {
    const result = await saveDocumentMetaBatch({
      relative_paths: selectedDocs.value.map((d) => d.relative_path),
      category: String(batchCategoryValue.value || '').trim(),
    })
    applyBatchResult(result, '分类已更新')
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '批量设置分类失败')
  } finally {
    batchSaving.value = false
  }
}

function openBatchTags(mode) {
  if (!selectedDocs.value.length) return
  batchTagMode.value = mode
  batchTagValue.value = ''
  batchTagVisible.value = true
}

async function saveBatchTags() {
  const tags = parseTagList(batchTagValue.value)
  if (!tags.length) {
    ElMessage.warning('请先填写标签')
    return
  }
  const payload = {
    relative_paths: selectedDocs.value.map((d) => d.relative_path),
  }
  if (batchTagMode.value === 'add') payload.add_tags = tags
  else if (batchTagMode.value === 'remove') payload.remove_tags = tags
  else payload.replace_tags = tags
  batchSaving.value = true
  try {
    const result = await saveDocumentMetaBatch(payload)
    applyBatchResult(result, '标签已更新')
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '批量更新标签失败')
  } finally {
    batchSaving.value = false
  }
}

function openBatchDelete() {
  if (!selectedDocs.value.length) return
  batchPurgeVersions.value = false
  batchDeleteVisible.value = true
}

async function saveBatchDelete() {
  const targets = [...selectedDocs.value]
  if (!targets.length) return
  batchSaving.value = true
  const failures = []
  for (const doc of targets) {
    try {
      await deleteDocument(doc.relative_path, batchPurgeVersions.value)
    } catch (error) {
      failures.push(`${doc.name}：${error.response?.data?.detail || '删除失败'}`)
    }
  }
  batchSaving.value = false
  batchDeleteVisible.value = false
  if (failures.length) {
    ElMessage.warning(
      `已删除 ${targets.length - failures.length} 篇；${failures[0]}`,
    )
  } else {
    ElMessage.success(`已删除 ${targets.length} 篇文档`)
  }
  selectedDocs.value = []
  await refresh()
}

async function handleBatchAi() {
  if (!selectedDocs.value.length || batchAiLoading.value) return
  batchAiLoading.value = true
  try {
    const result = await backfillAiMeta(
      false,
      selectedDocs.value.map((d) => d.relative_path),
    )
    aiMetaState.value = normalizeAiMetaState(result)
    if (result?.started === false) {
      ElMessage.info('没有需要重新生成的文档')
      return
    }
    ElMessage.success('已加入 AI 简介生成队列')
    startAiMetaPolling()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '启动 AI 重新生成失败')
  } finally {
    batchAiLoading.value = false
  }
}

// ---------------- 标签与分类管理（重命名/合并/删除） ----------------

function docsInCategory(value) {
  return documents.value.filter(
    (doc) => (String(doc.category || '').trim() || UNCATEGORIZED) === value,
  )
}

function docsWithTag(tag) {
  return documents.value.filter((doc) =>
    documentTags(doc, docMeta.value?.[doc.relative_path]).includes(tag),
  )
}

async function renameCategory(stat) {
  let value
  try {
    const prompt = await ElMessageBox.prompt(
      `把分类「${stat.label}」重命名为（改成已有分类即合并）：`,
      '重命名分类',
      {
        confirmButtonText: '重命名',
        cancelButtonText: '取消',
        inputValue: stat.label,
        inputPattern: /\S+/,
        inputErrorMessage: '分类不能为空',
      },
    )
    value = String(prompt.value || '').trim().slice(0, 100)
  } catch {
    return
  }
  if (!value || value === stat.label) return
  try {
    const result = await saveDocumentMetaBatch({
      relative_paths: docsInCategory(stat.value).map((d) => d.relative_path),
      category: value,
    })
    ElMessage.success(`分类已重命名（${result?.updated ?? 0} 篇）`)
    if (categoryFilter.value === stat.value) categoryFilter.value = ''
    await refresh({ silent: true })
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '重命名分类失败')
  }
}

async function clearCategory(stat) {
  try {
    await ElMessageBox.confirm(
      `将清空「${stat.label}」下 ${stat.count} 篇文档的分类，确定继续吗？`,
      '清空分类',
      { type: 'warning', confirmButtonText: '清空', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    const result = await saveDocumentMetaBatch({
      relative_paths: docsInCategory(stat.value).map((d) => d.relative_path),
      category: '',
    })
    ElMessage.success(`已清空分类（${result?.updated ?? 0} 篇）`)
    if (categoryFilter.value === stat.value) categoryFilter.value = ''
    await refresh({ silent: true })
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '清空分类失败')
  }
}

async function renameTag(stat) {
  let value
  try {
    const prompt = await ElMessageBox.prompt(
      `把标签「${stat.value}」重命名为（改成已有标签即合并）：`,
      '重命名标签',
      {
        confirmButtonText: '重命名',
        cancelButtonText: '取消',
        inputValue: stat.value,
        inputPattern: /\S+/,
        inputErrorMessage: '标签不能为空',
      },
    )
    value = String(prompt.value || '').trim().slice(0, 50)
  } catch {
    return
  }
  if (!value || value === stat.value) return
  try {
    const result = await saveDocumentMetaBatch({
      relative_paths: docsWithTag(stat.value).map((d) => d.relative_path),
      remove_tags: [stat.value],
      add_tags: [value],
    })
    ElMessage.success(`标签已重命名（${result?.updated ?? 0} 篇）`)
    tagFilter.value = tagFilter.value.filter((tag) => tag !== stat.value)
    await refresh({ silent: true })
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '重命名标签失败')
  }
}

async function deleteTag(stat) {
  try {
    await ElMessageBox.confirm(
      `将从 ${stat.count} 篇文档中删除标签「${stat.value}」，确定继续吗？`,
      '删除标签',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    const result = await saveDocumentMetaBatch({
      relative_paths: docsWithTag(stat.value).map((d) => d.relative_path),
      remove_tags: [stat.value],
    })
    ElMessage.success(`标签已删除（${result?.updated ?? 0} 篇）`)
    tagFilter.value = tagFilter.value.filter((tag) => tag !== stat.value)
    await refresh({ silent: true })
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '删除标签失败')
  }
}

// ---------------- 带去对话 ----------------

/** 把当前筛选结果作为知识库范围带到对话页 */
function askFiltered() {
  const docs = filteredDocuments.value
  if (!docs.length) {
    ElMessage.warning('当前筛选下没有文档')
    return
  }
  const paths = docs.map((doc) => doc.relative_path)
  const scope =
    paths.length === 1
      ? { type: 'doc', value: paths[0], label: docs[0].name }
      : { type: 'docs', values: paths, label: filterScopeLabel.value }
  seedChat({ scope })
  router.push({ path: '/' })
}

// ---------------- 文档 AI 元数据（简介/标签/分类） ----------------

function normalizeAiMetaState(state) {
  return {
    running: state?.running === true,
    total: Number(state?.total || 0),
    done: Number(state?.done || 0),
    failed: Number(state?.failed || 0),
    current: state?.current || '',
    error: state?.error || null,
  }
}

/** 轮询 AI 元数据生成进度，结束后刷新列表并提示 */
function startAiMetaPolling() {
  if (aiMetaPollTimer) return
  aiMetaPollTimer = setInterval(async () => {
    try {
      aiMetaState.value = normalizeAiMetaState(await getAiMetaStatus())
    } catch {
      return // 网络抖动不打断轮询
    }
    if (aiMetaState.value.running) return
    clearInterval(aiMetaPollTimer)
    aiMetaPollTimer = null
    const failed = aiMetaState.value.failed
    if (aiMetaState.value.error) {
      ElMessage.warning(`AI 元数据生成中断：${aiMetaState.value.error}`)
    } else if (failed) {
      ElMessage.warning(`AI 元数据生成完成，${failed} 篇失败（可在详情里重试）`)
    } else {
      ElMessage.success('AI 元数据生成完成')
    }
    await refresh({ silent: true })
  }, 2000)
}

async function handleAiBackfill() {
  if (aiMetaRunning.value) {
    startAiMetaPolling()
    ElMessage.info('AI 元数据正在生成中')
    return
  }
  try {
    const result = await backfillAiMeta(true)
    aiMetaState.value = normalizeAiMetaState(result)
    if (result?.started === false) {
      ElMessage.info(
        result.skip_reason === 'no_targets'
          ? '所有文档都已有 AI 简介'
          : '没有需要补全的文档',
      )
      return
    }
    ElMessage.success(`已开始生成 ${result.queued || aiMetaState.value.total} 篇文档的 AI 元数据`)
    startAiMetaPolling()
  } catch (error) {
    const detail = error.response?.data?.detail
    ElMessage.error(typeof detail === 'string' ? detail : '启动简介与标签生成失败')
  }
}

async function handleRegenerateMeta(row) {
  if (aiMetaRegenerating.value) return
  aiMetaRegenerating.value = row.relative_path
  try {
    const result = await regenerateAiMeta(row.relative_path)
    aiMetaState.value = normalizeAiMetaState(result)
    ElMessage.success('已加入生成队列')
    startAiMetaPolling()
  } catch (error) {
    const detail = error.response?.data?.detail
    ElMessage.error(typeof detail === 'string' ? detail : '重新生成失败')
  } finally {
    aiMetaRegenerating.value = ''
  }
}

async function handleAdoptAiCategory(row) {
  try {
    await adoptAiCategory(row.relative_path)
    ElMessage.success('已采用 AI 分类')
    await refresh({ silent: true })
  } catch (error) {
    const detail = error.response?.data?.detail
    ElMessage.error(typeof detail === 'string' ? detail : '采纳失败')
  }
}

async function handleIgnoreAiCategory(row) {
  try {
    await ignoreAiCategory(row.relative_path)
    ElMessage.success('已忽略 AI 分类建议')
    await refresh({ silent: true })
  } catch (error) {
    const detail = error.response?.data?.detail
    ElMessage.error(typeof detail === 'string' ? detail : '忽略失败')
  }
}

/** 把当前列表快照写入本地缓存（超限不写：只是下次刷新慢一点，不影响使用） */
function writeDocsCache() {
  try {
    const payload = JSON.stringify({
      savedAt: Date.now(),
      documents: documents.value,
      meta: docMeta.value,
      status: status.value,
      health: health.value,
    })
    if (payload.length > DOCS_CACHE_MAX_CHARS) return
    localStorage.setItem(DOCS_CACHE_KEY, payload)
  } catch {
    // localStorage 不可用或配额满：忽略
  }
}

async function refresh({ silent = false } = {}) {
  docsRefreshing.value = true
  // 索引状态/健康依赖 OpenSearch：启动阶段可能较慢或暂时失败，但不阻塞文档列表先渲染
  const indexPromise = Promise.all([
    getIndexStatus().catch(() => null),
    getIndexHealth().catch(() => null),
  ])
  try {
    const [docs, metas] = await Promise.all([
      listDocuments(),
      getDocumentMeta().catch(() => ({})),
    ])
    documents.value = docs
    docMeta.value = metas || {}
    // 详情抽屉打开时同步最新行数据（分类/标签可能刚在对话框里改过）
    if (docDetail.value) {
      docDetail.value =
        docs.find((d) => d.relative_path === docDetail.value.relative_path) || docDetail.value
    }
    tableLoading.value = false
    lastLoadedAt = Date.now()
    lastSyncedAt.value = Date.now()
    docsStale.value = false
    writeDocsCache()
  } catch (error) {
    // 刷新失败（含静默刷新）：保留旧数据但挂持续可见的过期提示条，不再静默假装是最新
    docsStale.value = true
    if (!silent) ElMessage.error(error.response?.data?.detail || '获取数据失败，请确认后端已启动')
  }
  try {
    const [indexStatus, indexHealth] = await indexPromise
    if (indexStatus) status.value = indexStatus
    if (indexHealth) health.value = indexHealth
    writeDocsCache()
  } finally {
    docsRefreshing.value = false
  }
}

async function loadHealth() {
  try {
    health.value = await getIndexHealth()
    writeDocsCache()
  } catch (error) {
    const detail = error.response?.data?.detail || '读取索引健康失败'
    // 挂到健康卡的持久错误行（带重试），不只弹 toast
    health.value = { ...(health.value || {}), error: detail }
  }
}

async function handleRefreshIndex() {
  if (refreshingIndex.value) return
  refreshingIndex.value = true
  try {
    health.value = await refreshIndex()
    status.value = health.value
    if (health.value?.ingest?.running) {
      // 后台增量已启动（或本来就在跑）：挂轮询显示进度，避免长任务看起来“没反应”
      startIngestPolling()
      ElMessage.success('增量索引已在后台开始，进度见上方状态')
    } else {
      ElMessage.success('增量索引已应用')
    }
    await refresh({ silent: true })
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '增量更新失败')
  } finally {
    refreshingIndex.value = false
  }
}

async function handleUpload() {
  // el-upload 组件实例未暴露 uploadFiles（Element Plus 2.9 只暴露
  // abort/submit/clearFiles/handleStart/handleRemove），必须用
  // v-model:file-list 绑定的本地数组读文件
  const files = fileList.value.map((item) => item.raw).filter(Boolean)
  if (!files.length) {
    ElMessage.warning('请先选择要上传的文件')
    return
  }
  uploading.value = true
  let ok = 0
  let skipped = 0
  let pending = 0
  let asyncIngest = false
  const failures = []
  try {
    // 逐文件上传：查重冲突（409）时弹确认，逐文件决策互不阻塞
    for (let i = 0; i < files.length; i += 1) {
      uploadProgress.value = `${i + 1}/${files.length} ${files[i].name}`
      try {
        const result = await uploadOne(files[i])
        asyncIngest = asyncIngest || !!result.indexAsync
        if (result.status === 'ok') ok += 1
        else if (result.status === 'pending') {
          ok += 1
          pending += 1
        } else skipped += 1
      } catch (error) {
        failures.push(`${files[i].name}：${error.message || '上传失败'}`)
      }
    }
  } finally {
    uploading.value = false
    uploadProgress.value = ''
    // 清空上传组件内部的文件列表
    uploadRef.value?.clearFiles()
    fileList.value = []
    await refresh()
  }
  if (asyncIngest) startIngestPolling()
  const parts = []
  if (ok) parts.push(`成功 ${ok} 个`)
  if (skipped) parts.push(`跳过 ${skipped} 个`)
  if (pending) parts.push(`${pending} 个待重建索引后生效`)
  if (failures.length) parts.push(`失败 ${failures.length} 个（${failures[0]}）`)
  if (failures.length || pending) ElMessage.warning(parts.join('，'))
  else ElMessage.success(parts.join('，') || '没有可上传的文件')
}

/** 上传单个文件：正常直传；409 查重冲突时弹窗确认，确认后带版本号重传。 */
async function uploadOne(raw) {
  try {
    const result = await uploadDocuments([raw])
    return {
      status: result?.indexPending ? 'pending' : 'ok',
      indexAsync: !!result?.indexAsync,
    }
  } catch (error) {
    const status = error.response?.status
    const detail = error.response?.data?.detail
    if (status !== 409 || !detail || !Array.isArray(detail.files) || !detail.files.length) {
      throw new Error(typeof detail === 'string' ? detail : '上传失败', { cause: error })
    }
    const decision = await openUploadConflict(raw.name, detail.files[0])
    if (!decision) return { status: 'skipped', indexAsync: false }
    const result = await uploadDocuments([raw], {
      conflictPolicy: 'proceed',
      archiveVersionNo: decision.versionNo,
      archiveNote: decision.note,
    })
    return {
      status: result?.indexPending ? 'pending' : 'ok',
      indexAsync: !!result?.indexAsync,
    }
  }
}

/** 网页剪藏：URL 后端抓取，或浏览器粘贴 HTML/纯文本，之后统一后台增量索引。 */
async function handleWebImport() {
  const mode = webImportMode.value
  const form = webImportForm.value
  if (mode === 'url') {
    if (!/^https?:\/\//i.test(form.url.trim())) {
      ElMessage.warning('请输入 http/https 网址')
      return
    }
  } else if (!form.captured) {
    ElMessage.warning('请先在粘贴区按 Ctrl+V 粘贴网页内容')
    return
  }
  const totalChars = form.html.length + form.text.length
  if (totalChars > 5_000_000) {
    ElMessage.warning(
      `粘贴内容过大（约 ${Math.round(totalChars / 10000)} 万字符），请只复制正文或分次导入`,
    )
    return
  }
  webImporting.value = true
  try {
    const base = {
      url: form.url.trim(),
      title: form.title.trim() || null,
    }
    const result =
      mode === 'html'
        ? await importWebHtml({ ...base, html: form.html, text: form.text })
        : await importWebPage(base)
    webImportVisible.value = false
    resetWebImportForm()
    await refresh({ silent: true })
    if (result.status === 'duplicate') {
      ElMessage.info(`页面内容已存在：${result.duplicate_of || result.relative_path}`)
      return
    }
    if (result.indexAsync) startIngestPolling()
    if (result.status === 'replaced') {
      ElMessage.success(`《${result.title}》已更新，旧版本归档为 ${result.archived_version_no || '历史版本'}`)
    } else if (result.warnings?.length) {
      ElMessage.warning(`《${result.title}》已保存；${result.warnings[0]}`)
    } else {
      ElMessage.success(`《${result.title}》已保存，后台索引中`)
    }
  } catch (error) {
    const detail = error.response?.data?.detail
    ElMessage.error(typeof detail === 'string' ? detail : error.message || '网页导入失败')
  } finally {
    webImporting.value = false
  }
}

/** 切到「粘贴网页」时聚焦粘贴区，打开对话框后可直接 Ctrl+V。 */
function handleWebImportTabChange(name) {
  if (name === 'html') {
    nextTick(() => webPasteZoneRef.value?.focus())
  }
}

/** 捕获浏览器复制内容里的 text/html（整页或划选）；没有 HTML 时退回纯文本。 */
function handleWebPaste(event) {
  const data = event.clipboardData
  const html = data?.getData('text/html') || ''
  const text = data?.getData('text/plain') || ''
  webImportForm.value.html = html
  // 纯文本始终保留：HTML 是空壳/提取失败时后端会退回纯文本
  webImportForm.value.text = text
  webImportForm.value.captured = (html || text).length
  if (!webImportForm.value.captured) {
    ElMessage.warning('剪贴板里没有可导入的网页内容')
  }
}

function clearWebPaste() {
  webImportForm.value.html = ''
  webImportForm.value.text = ''
  webImportForm.value.captured = 0
}

function resetWebImportForm() {
  webImportForm.value = { url: '', title: '', html: '', text: '', captured: 0 }
}

// ---------------- 后台增量索引轮询 ----------------

/** 后台索引剩余文件数（账本差异即待索引集合，ingest 状态之外也算进度）。 */
const ingestPendingText = computed(() => {
  const st = health.value?.ingest || {}
  const queued =
    Number(health.value?.added_count || 0) + Number(health.value?.changed_count || 0)
  if (st.running && queued > 0) return `（剩余约 ${queued} 个文件）`
  if (st.running && st.reason === 'upload') return ''
  return ''
})

// ---------------- 索引任务（重建/入库/单文件重解析） ----------------

const lastJob = computed(() => health.value?.last_job || null)

const ocrStats = computed(() => {
  const reports = health.value?.parse_reports || {}
  let pages = 0
  let failed = 0
  let truncated = 0
  for (const report of Object.values(reports)) {
    if (!report || typeof report !== 'object') continue
    pages += Number(report.vlm_pages || 0)
    failed += Number(report.vlm_failed_pages || 0)
    if (report.vlm_truncated) truncated += 1
  }
  return { pages, failed, truncated }
})
const JOB_KIND_LABELS = { rebuild: '重建索引', ingest: '增量索引', reparse: '单文件重解析' }
const JOB_STATUS_LABELS = {
  queued: '排队',
  running: '进行中',
  canceling: '取消中',
  cancelled: '已取消',
  succeeded: '完成',
  failed: '失败',
  interrupted: '已中断',
}
const jobKindLabel = (kind) => JOB_KIND_LABELS[kind] || kind
const jobStatusLabel = (status) => JOB_STATUS_LABELS[status] || status
function jobDisplayStatus(job) {
  // 取消请求已受理但线程还在当前文件里：状态仍是 running，phase 已是 canceling
  return job?.phase === 'canceling' ? 'canceling' : job?.status
}
function jobStatusTag(status) {
  if (status === 'succeeded') return 'success'
  if (status === 'failed') return 'danger'
  if (status === 'interrupted' || status === 'canceling') return 'warning'
  return 'info'
}
const jobLabel = computed(() => {
  const job = lastJob.value
  if (!job) return ''
  return `${jobKindLabel(job.kind)} · ${jobStatusLabel(jobDisplayStatus(job))}`
})
const jobTagType = computed(() => jobStatusTag(jobDisplayStatus(lastJob.value)))
function formatJobProgress(job) {
  const p = job?.progress || {}
  const filesTotal = Number(p.files_total || 0)
  const filesDone = Number(p.files_done || 0)
  const pagesTotal = Number(p.pages_total || 0)
  const pagesDone = Number(p.pages_done || 0)
  const parts = []
  if (filesTotal > 1) parts.push(`${filesDone}/${filesTotal} 个文件`)
  // 重建解析阶段按当前文件刷新页数（files_total<=1 时就是单文件进度）
  if (pagesTotal && pagesDone <= pagesTotal) {
    parts.push(`${filesTotal > 1 ? '当前 ' : ''}${pagesDone}/${pagesTotal} 页`)
  }
  return parts.join(' · ')
}
const jobProgressText = computed(() => formatJobProgress(lastJob.value))
const canRetryJob = computed(() => {
  const job = lastJob.value
  return (
    !!job &&
    ['failed', 'interrupted', 'cancelled'].includes(job.status) &&
    ['rebuild', 'ingest'].includes(job.kind)
  )
})

function handleJobRetry() {
  const job = lastJob.value
  if (!job) return
  if (job.kind === 'rebuild') return handleRebuild()
  return handleRefreshIndex()
}

// ---------------- 任务历史与取消 ----------------

const jobHistoryVisible = ref(false)
const jobHistory = ref([])
const jobHistoryLoading = ref(false)
const cancellingJobId = ref('')
const deletingJobId = ref('')
const clearingJobs = ref(false)
let jobHistoryTimer = null

const hasFinishedJobs = computed(() =>
  jobHistory.value.some((job) => job.status !== 'running'),
)

function openJobHistory() {
  jobHistoryVisible.value = true
}

async function loadJobHistory() {
  jobHistoryLoading.value = true
  try {
    const data = await listIndexJobs(50)
    jobHistory.value = data.jobs || []
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '读取任务历史失败')
  } finally {
    jobHistoryLoading.value = false
    scheduleJobHistoryPoll()
  }
}

function scheduleJobHistoryPoll() {
  stopJobHistoryPolling()
  if (!jobHistoryVisible.value) return
  const active = jobHistory.value.some((job) =>
    ['running', 'canceling'].includes(job.status),
  )
  if (!active) return
  jobHistoryTimer = setTimeout(async () => {
    jobHistoryTimer = null
    await loadJobHistory()
  }, 3000)
}

function stopJobHistoryPolling() {
  if (jobHistoryTimer) {
    clearTimeout(jobHistoryTimer)
    jobHistoryTimer = null
  }
}

async function handleCancelJob(job) {
  if (!job) return
  try {
    await ElMessageBox.confirm(
      `确定取消「${jobKindLabel(job.kind)}」吗？取消会在下一个解析/嵌入检查点生效（大文件可能需等当前文件解析结束），已完成的文件保留。`,
      '取消索引任务',
      { type: 'warning', confirmButtonText: '取消任务', cancelButtonText: '继续执行' },
    )
  } catch {
    return
  }
  cancellingJobId.value = job.id
  try {
    await cancelIndexJob(job.id)
    ElMessage.success('已请求取消，任务会在当前步骤结束后停止')
    await loadHealth()
    if (health.value?.last_job?.status === 'running') startJobPolling()
    if (jobHistoryVisible.value) await loadJobHistory()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '取消失败')
  } finally {
    cancellingJobId.value = ''
  }
}

async function handleDeleteJob(job) {
  if (!job || job.status === 'running') return
  try {
    await ElMessageBox.confirm(
      `删除「${jobKindLabel(job.kind)}」这条任务记录？只删除历史记录，不影响已建索引与文档。`,
      '删除任务记录',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  deletingJobId.value = job.id
  try {
    await deleteIndexJob(job.id)
    ElMessage.success('任务记录已删除')
    await loadJobHistory()
    await loadHealth()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '删除任务记录失败')
  } finally {
    deletingJobId.value = ''
  }
}

async function handleClearJobs() {
  try {
    await ElMessageBox.confirm(
      '清空所有已结束的任务记录（失败/取消/完成）？运行中的任务会保留。只删记录，不影响索引与文档。',
      '清理任务历史',
      { type: 'warning', confirmButtonText: '清理', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  clearingJobs.value = true
  try {
    const result = await clearIndexJobs()
    ElMessage.success(`已清理 ${result.deleted || 0} 条任务记录`)
    await loadJobHistory()
    await loadHealth()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '清理任务记录失败')
  } finally {
    clearingJobs.value = false
  }
}

function jobDuration(job) {
  if (!job?.started_at) return '-'
  const start = new Date(job.started_at).getTime()
  const end = job.finished_at ? new Date(job.finished_at).getTime() : Date.now()
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return '-'
  const seconds = Math.round((end - start) / 1000)
  if (seconds < 60) return `${seconds} 秒`
  return `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`
}

let ingestPollTimer = null

/**
 * 轮询 /api/index/health 直到后台增量索引结束（上传/改名/恢复版本触发）。
 * 页面刷新/切换回来时若索引仍在跑，onMounted 也会重新挂上轮询。
 */
function startIngestPolling() {
  if (ingesting.value || ingestPollTimer) return
  ingesting.value = true
  const startedAt = Date.now()
  ingestPollTimer = setInterval(async () => {
    try {
      health.value = await getIndexHealth()
    } catch {
      return // 网络抖动不打断轮询
    }
    const st = health.value?.ingest || {}
    if (!st.running) {
      clearInterval(ingestPollTimer)
      ingestPollTimer = null
      ingesting.value = false
      if (st.error) {
        ElMessage.warning(`后台索引结束：${st.error}`)
      } else if (st.note) {
        ElMessage.info(`后台索引结束：${st.note}`)
      } else {
        ElMessage.success('后台索引完成，知识库已更新')
      }
      await refresh({ silent: true })
      return
    }
    // 兜底上限：异常卡住时停止轮询（索引仍在后台跑，手动刷新可看结果）
    if (Date.now() - startedAt > 15 * 60 * 1000) {
      clearInterval(ingestPollTimer)
      ingestPollTimer = null
      ingesting.value = false
      ElMessage.info('后台索引仍在进行，可稍后手动刷新查看进度')
    }
  }, 2000)
}

let jobPollTimer = null

/** 轮询任务账本，直到最近一次重建/入库结束（页面刷新后也能继续显示）。 */
function startJobPolling() {
  if (jobPollTimer) return
  jobPollTimer = setInterval(async () => {
    try {
      health.value = await getIndexHealth()
    } catch {
      return // 网络抖动不打断轮询
    }
    const job = health.value?.last_job
    if (!job || job.status !== 'running') {
      clearInterval(jobPollTimer)
      jobPollTimer = null
      await refresh({ silent: true })
    }
  }, 2000)
}

function openUploadConflict(fileName, check) {
  uploadConflictForm.value = {
    fileName,
    conflicts: check.conflicts || [],
    wouldReplace: !!check.would_replace,
    versionNo: check.suggested_version_no || 'v1',
    note: '',
  }
  uploadConflictVisible.value = true
  return new Promise((resolve) => {
    uploadConflictResolver = resolve
  })
}

function resolveUploadConflict(confirm) {
  if (confirm && uploadConflictForm.value.wouldReplace && !uploadConflictForm.value.versionNo.trim()) {
    ElMessage.warning('请先为旧版本填写归档版本号')
    return
  }
  const form = uploadConflictForm.value
  uploadConflictVisible.value = false
  const resolver = uploadConflictResolver
  uploadConflictResolver = null
  if (resolver) {
    resolver(
      confirm ? { versionNo: form.versionNo.trim(), note: form.note.trim() } : null,
    )
  }
}

function onConflictDialogClose() {
  // 点右上角关闭 = 跳过此文件（否则上传循环里的 Promise 会悬挂）
  if (uploadConflictResolver) resolveUploadConflict(null)
}

function conflictTagType(kind) {
  if (kind === 'identical') return 'danger'
  if (kind === 'same_name' || kind === 'near_duplicate') return 'warning'
  return 'info'
}

function conflictTagText(kind) {
  return (
    {
      same_name: '同名',
      identical: '内容相同',
      similar_name: '名称相似',
      near_duplicate: '疑似重复',
    }[kind] || kind
  )
}

async function handleDelete(row) {
  // 先查历史版本数量：有版本时在确认文案里明示将一并删除
  let versionCount = 0
  try {
    const data = await listDocumentVersions(row.relative_path)
    versionCount = (data.versions || []).length
  } catch {
    // 读取失败不阻塞删除
  }
  const versionHint = versionCount
    ? `该文档有 ${versionCount} 个历史版本，将一并删除（不可恢复）。`
    : ''
  try {
    await ElMessageBox.confirm(
      `确定删除「${row.name}」吗？删除后会重建索引。${versionHint}`,
      '提示',
      { type: 'warning' },
    )
  } catch {
    return // 用户取消
  }
  try {
    await deleteDocument(row.relative_path, versionCount > 0)
    ElMessage.success('已删除并重建索引')
    await refresh()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '删除失败')
  }
}

async function handleRebuild() {
  try {
    await ElMessageBox.confirm(
      '重建会重新解析并嵌入全部文档，在后台执行（期间旧索引继续可用），可能耗时较长，确定继续吗？',
      '提示',
      { type: 'warning' },
    )
  } catch {
    return
  }
  rebuilding.value = true
  try {
    const result = await rebuildIndex()
    if (result?.started === false && result?.reason === 'already_running') {
      ElMessage.info('索引重建已在后台进行中')
    } else {
      ElMessage.success('索引重建已转入后台，完成后自动切换；期间旧索引继续可检索')
    }
    status.value = await getIndexStatus()
    await loadHealth()
    startJobPolling()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '重建失败')
  } finally {
    rebuilding.value = false
  }
}

function openChangeDir() {
  changeDirForm.value = { path: status.value.data_dir || '' }
  changeDirVisible.value = true
}

async function saveChangeDir() {
  const path = changeDirForm.value.path.trim()
  if (!path) {
    ElMessage.warning('请输入新的目录路径')
    return
  }
  changeDirSaving.value = true
  try {
    const result = await setDataDir(path)
    changeDirVisible.value = false
    ElMessage.success(result.hint || '目录已切换')
    // 切换到新目录后刷新列表（可能为空目录）与状态
    documents.value = []
    await refresh()
    if (documents.value.length) {
      // 新目录有文档但索引未建：引导用户重建
      ElMessage.info('新目录包含文档但索引尚未建立，请点击「重建索引」')
    }
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '更改目录失败')
  } finally {
    changeDirSaving.value = false
  }
}

function handlePreview(row) {
  docViewerApi?.open?.(row.relative_path)
}

// ---------------- 相关文档 / 索引分布 / 智能标签 ----------------

async function openRelated(row) {
  relatedSource.value = row.name || row.relative_path || ''
  relatedItems.value = []
  relatedVisible.value = true
  relatedLoading.value = true
  try {
    const data = await getRelatedDocuments(row.relative_path, 5)
    relatedItems.value = data.items || []
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '查找相关文档失败')
  } finally {
    relatedLoading.value = false
  }
}

function previewRelated(item) {
  if (item?.relative_path) docViewerApi?.open?.(item.relative_path)
}

async function openIndexStats() {
  statsVisible.value = true
  statsLoading.value = true
  try {
    statsData.value = await getIndexStats(20)
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '读取索引分布失败')
  } finally {
    statsLoading.value = false
  }
}

async function suggestTags() {
  if (!metaForm.value.relative_path || tagSuggesting.value) return
  tagSuggesting.value = true
  try {
    const data = await getTagSuggestions(metaForm.value.relative_path, 8)
    const existing = String(metaForm.value.tags || '')
      .split(/[,，]/)
      .map((s) => s.trim())
      .filter(Boolean)
    const incoming = (data.tags || []).map((t) => t.tag).filter(Boolean)
    metaForm.value.tags = [...new Set([...existing, ...incoming])].join(', ')
    if (incoming.length) {
      ElMessage.success(`已加入 ${incoming.length} 个候选标签，可手动修改`)
    } else {
      ElMessage.info('没有找到明显的标签候选')
    }
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '生成标签建议失败')
  } finally {
    tagSuggesting.value = false
  }
}

function scrollToUpload() {
  uploadCardRef.value?.$el?.scrollIntoView({ behavior: 'smooth', block: 'start' })
}

// ---------------- 单文件重解析 ----------------

async function handleReparse(row) {
  if (reparsingPath.value) return
  try {
    await ElMessageBox.confirm(
      `重新解析「${row.name}」会重新提取文本并重嵌该文件（缓存优先；大文件可能耗时），期间其他检索不受影响。确定继续吗？`,
      '重新解析文档',
      { type: 'warning', confirmButtonText: '开始解析', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  reparsingPath.value = row.relative_path
  try {
    const result = await reparseIndex(row.relative_path)
    const chars = Number(result?.report?.chars || 0)
    ElMessage.success(
      chars
        ? `重新解析完成（${chars} 字符），索引已更新`
        : '重新解析完成，索引已更新',
    )
    await refresh()
    await loadHealth()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '重新解析失败')
  } finally {
    reparsingPath.value = ''
  }
}

// ---------------- 检索测试 ----------------

function openSearchTest() {
  // 检索范围统一在抽屉里选择；没有筛选条件时「当前筛选」等同全库，回落到全部文档
  if (searchScope.value !== 'filtered' || !filtersActive.value) {
    searchScope.value = 'all'
  }
  searchVisible.value = true
}

async function runSearchTest() {
  const question = searchQuestion.value.trim()
  if (!question) {
    ElMessage.warning('请输入检索问题')
    return
  }
  const paths =
    searchScope.value === 'filtered'
      ? filteredDocuments.value.map((d) => d.relative_path)
      : []
  if (searchScope.value === 'filtered' && !paths.length) {
    ElMessage.warning('当前筛选下没有文档，请调整筛选条件')
    return
  }
  searchLoading.value = true
  try {
    const data = await searchIndex(question, paths)
    searchResults.value = data.results || []
    searchRan.value = true
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '检索失败')
  } finally {
    searchLoading.value = false
  }
}

async function openMetaEdit(row) {
  // 已有元数据（备注/简介等）先读全量，避免只有列表里的 category/tags
  let meta = docMeta.value?.[row.relative_path] || {}
  try {
    const metas = await getDocumentMeta()
    meta = metas?.[row.relative_path] || meta
  } catch {
    // 读取失败不阻塞编辑（退回列表刷新时缓存的元数据）
  }
  metaForm.value = {
    relative_path: row.relative_path,
    name: row.name,
    category: row.category || '',
    tags: row.tags || '',
    notes: meta.notes || '',
    description: row.description || meta.description || '',
    ai_category: row.ai_category || meta.ai_category || '',
  }
  metaEditVisible.value = true
}

async function saveMeta() {
  const form = metaForm.value
  metaSaving.value = true
  try {
    await saveDocumentMeta({
      relative_path: form.relative_path,
      category: (form.category || '').trim(),
      tags: (form.tags || '').trim(),
      notes: form.notes || null,
      description: form.description || '',
    })
    metaEditVisible.value = false
    ElMessage.success('分类已保存')
    await refresh()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '保存失败')
  } finally {
    metaSaving.value = false
  }
}

// ---------------- 重命名 ----------------

function openRename(row) {
  renameForm.value = { relativePath: row.relative_path, oldName: row.name, newName: row.name }
  renameVisible.value = true
}

async function saveRename() {
  const form = renameForm.value
  const name = form.newName.trim()
  if (!name) {
    ElMessage.warning('请输入新文件名')
    return
  }
  if (name === form.oldName) {
    renameVisible.value = false
    return
  }
  renameSaving.value = true
  try {
    await renameDocument(form.relativePath, name)
    renameVisible.value = false
    ElMessage.success('已重命名并重建索引')
    await refresh()
  } catch (error) {
    const detail = error.response?.data?.detail
    ElMessage.error(typeof detail === 'string' ? detail : '重命名失败')
  } finally {
    renameSaving.value = false
  }
}

// ---------------- 版本管理 ----------------

async function loadVersions(relativePath) {
  versionsLoading.value = true
  try {
    versionsData.value = await listDocumentVersions(relativePath)
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '读取版本列表失败')
  } finally {
    versionsLoading.value = false
  }
}

function openVersions(row) {
  versionsData.value = {
    doc_relative_path: row.relative_path,
    name: row.name,
    current: null,
    suggested_version_no: 'v1',
    versions: [],
  }
  versionsVisible.value = true
  loadVersions(row.relative_path)
}

// ---------------- 归档为历史版本 ----------------

function openArchive(row) {
  archiveForm.value = {
    sourcePath: row.relative_path,
    sourceName: row.name,
    targetPath: '',
    versionNo: 'v1',
    note: '',
  }
  archiveVisible.value = true
}

function openArchiveFromVersions() {
  const rel = versionsData.value.doc_relative_path
  const row = documents.value.find((d) => d.relative_path === rel)
  if (!row) {
    ElMessage.warning('主文档不在当前列表中')
    return
  }
  versionsVisible.value = false
  openArchive(row)
}

// 选定主文档后自动预填建议版本号（用户可改）
watch(
  () => archiveForm.value.targetPath,
  async (target) => {
    if (!target || !archiveVisible.value) return
    try {
      const data = await listDocumentVersions(target)
      archiveForm.value.versionNo = data.suggested_version_no || 'v1'
    } catch {
      // 预填失败保留当前值
    }
  },
)

async function saveArchive() {
  const form = archiveForm.value
  if (!form.targetPath) {
    ElMessage.warning('请选择归属主文档')
    return
  }
  if (!form.versionNo.trim()) {
    ElMessage.warning('请填写版本号')
    return
  }
  archiveSaving.value = true
  try {
    await archiveDocumentVersion({
      source_path: form.sourcePath,
      target_path: form.targetPath,
      version_no: form.versionNo.trim(),
      note: form.note.trim(),
    })
    archiveVisible.value = false
    ElMessage.success(`已归档为《${form.targetPath}》的历史版本`)
    await refresh()
    if (versionsVisible.value) await loadVersions(versionsData.value.doc_relative_path)
  } catch (error) {
    const detail = error.response?.data?.detail
    ElMessage.error(typeof detail === 'string' ? detail : '归档失败')
  } finally {
    archiveSaving.value = false
  }
}

// ---------------- 恢复 / 删除历史版本 ----------------

function openRestore(row) {
  restoreForm.value = {
    versionId: row.id,
    versionNo: row.version_no,
    newVersionNo: versionsData.value.suggested_version_no || 'v1',
    note: '',
  }
  restoreVisible.value = true
}

async function saveRestore() {
  const form = restoreForm.value
  if (!form.newVersionNo.trim()) {
    ElMessage.warning('请为被替换的当前版本指定版本号')
    return
  }
  restoreSaving.value = true
  try {
    const result = await restoreDocumentVersion(form.versionId, {
      new_version_no: form.newVersionNo.trim(),
      note: form.note.trim(),
    })
    restoreVisible.value = false
    ElMessage.success('已恢复历史版本并重建索引')
    await refresh()
    await loadVersions(result.new_relative_path || versionsData.value.doc_relative_path)
  } catch (error) {
    const detail = error.response?.data?.detail
    ElMessage.error(typeof detail === 'string' ? detail : '恢复失败')
  } finally {
    restoreSaving.value = false
  }
}

async function handleDeleteVersion(row) {
  try {
    await ElMessageBox.confirm(
      `确定彻底删除历史版本「${row.version_no}」（${row.original_name}）吗？归档文件将被删除，不可恢复。`,
      '提示',
      { type: 'warning' },
    )
  } catch {
    return
  }
  try {
    const data = await deleteDocumentVersion(row.id)
    versionsData.value = { ...versionsData.value, versions: data.versions || [] }
    ElMessage.success('已删除该历史版本')
  } catch (error) {
    const detail = error.response?.data?.detail
    ElMessage.error(typeof detail === 'string' ? detail : '删除版本失败')
  }
}

onMounted(() => {
  if (docsCardRef.value?.$el && typeof ResizeObserver !== 'undefined') {
    docsResizeObserver = new ResizeObserver((entries) => {
      const width = entries[0]?.contentRect?.width || 0
      // 精简后完整表格约需 820px 卡片宽度（300 文档 + 100 + 170 + 210 操作 + 内边距）
      narrowTable.value = width > 0 && width < 820
    })
    docsResizeObserver.observe(docsCardRef.value.$el)
  }
  // 有本地缓存时首屏直接用快照渲染（不闪 loading），后台再静默更新
  if (!cacheHydrated) tableLoading.value = true
  refresh().finally(() => {
    tableLoading.value = false
    // 页面刷新时后台索引仍在跑：重新挂上轮询（上传入口只在触发方挂）
    if (health.value?.ingest?.running) startIngestPolling()
    if (health.value?.last_job?.status === 'running') startJobPolling()
    // AI 元数据仍在后台生成：恢复按钮进度与轮询
    const aiMeta = health.value?.ai_meta
    if (aiMeta?.running) {
      aiMetaState.value = normalizeAiMetaState(aiMeta)
      startAiMetaPolling()
    }
  })
})

onActivated(() => {
  // keep-alive 复用：超过 TTL 才静默刷新，避免每次切回重新加载
  if (Date.now() - lastLoadedAt > 60_000) refresh({ silent: true })
})

// 启动横幅轮询到依赖就绪后，自动刷新一次索引状态与健康
watch(
  () => startupStatusState.ready,
  (ready, prev) => {
    if (ready === true && prev === false) refresh({ silent: true })
  },
)

onBeforeUnmount(() => {
  stopJobHistoryPolling()
  if (aiMetaPollTimer) {
    clearInterval(aiMetaPollTimer)
    aiMetaPollTimer = null
  }
  docsResizeObserver?.disconnect()
  docsResizeObserver = null
})
</script>

<style scoped>
.knowledge-page {
  height: 100%;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

/* 卡片不被 flex 压缩：文档很多、列表很高时页面整体滚动，
   三张卡片（状态/上传/列表）各自完整显示基本信息 */
.knowledge-page > :deep(.el-card) {
  flex-shrink: 0;
}

.knowledge-page :deep(.el-card) {
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
}

.header-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.header-row .header-end {
  margin-left: auto;
  flex-wrap: wrap;
  justify-content: flex-end;
  row-gap: 6px;
}

.card-title {
  margin: 0;
  font-size: var(--font-lg);
  font-weight: 600;
}

.status-row {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.data-dir {
  margin-top: 8px;
  color: var(--text-3);
  font-size: var(--font-xs);
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  word-break: break-all;
}

.change-dir-btn {
  flex-shrink: 0;
}

/* 索引健康：与数据目录同区展示，差异文件折叠展开 */
.health-row {
  margin-top: 10px;
  display: flex;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: 8px;
  font-size: var(--font-xs);
  color: var(--text-3);
}

.health-meta {
  flex: 1 1 200px;
  min-width: 0;
  padding-top: 2px;
}

.health-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.health-actions .el-button + .el-button {
  margin-left: 0;
}

.job-row {
  margin-top: 8px;
  display: flex;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: 8px;
  font-size: var(--font-xs);
  color: var(--text-3);
}

.job-meta {
  flex: 1 1 220px;
  min-width: 0;
  padding-top: 2px;
  line-height: 1.6;
}

/* 失败/错误任务：整行给危险色底，错误文本可读性优先 */
.job-row.has-error {
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  background: color-mix(in srgb, var(--el-color-danger) 8%, transparent);
}

.job-row.has-error .job-meta {
  color: var(--danger-text);
}

.job-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.job-actions .el-button + .el-button {
  margin-left: 0;
}

.health-files {
  margin-top: 8px;
}

.health-file {
  font-family: var(--font-mono);
  font-size: var(--font-2xs);
  line-height: 1.6;
  color: var(--text-2);
  word-break: break-all;
}

.dir-hint {
  font-size: var(--font-xs);
  color: var(--text-3);
  line-height: 1.6;
  background: var(--bg-hover, rgba(128, 128, 128, 0.06));
  border-radius: var(--radius-sm);
  padding: 8px 10px;
  margin-top: 2px;
}

.upload-button {
  margin-top: 12px;
}

/* 卡片视图里上传区与状态并排：压缩拖拽区高度，避免左列被上传独占 */
.upload-card :deep(.el-upload-dragger) {
  padding: 18px 14px;
}

/* 后台索引提示条（上传落盘后解析+嵌入在后台进行） */
.ingest-hint {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 6px;
  color: var(--primary-text);
  font-size: var(--font-xs, 12px);
  line-height: 1.6;
}

/* 网页剪藏说明 */
.web-import-hint {
  color: var(--text-3);
  font-size: var(--font-xs, 12px);
  line-height: 1.6;
  margin-top: -4px;
}

/* 浏览器粘贴导入区 */
.web-paste-zone {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-height: 132px;
  padding: 16px;
  border: 1px dashed var(--border);
  border-radius: var(--radius-sm);
  background: var(--bg-hover, rgba(128, 128, 128, 0.04));
  color: var(--text-2);
  font-size: var(--font-sm);
  text-align: center;
  cursor: text;
  outline: none;
}

.web-paste-zone:focus {
  border-color: var(--primary-text);
}

.web-paste-count {
  color: var(--text-1);
}

.web-paste-sub {
  color: var(--text-3);
  font-size: var(--font-xs, 12px);
}

.web-paste-meta {
  margin-top: 12px;
}

/* 文档筛选条：关键词 + 分类 + 标签 + 范围操作 */
.docs-toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 12px;
}

.docs-search {
  width: 220px;
}

.category-filter {
  width: 170px;
}

.tag-filter {
  width: 220px;
}

/* 标签下拉项：标签名左、计数/AI 标记右；选中 chip 只用 label（纯标签名） */
.tag-option {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.tag-option-meta {
  color: var(--text-3);
  font-size: var(--font-xs);
}

.toolbar-spacer {
  flex: 1 1 24px;
}

/* 筛选区换行时，「就筛选出的 N 篇提问」单独成行也保持靠右 */
.docs-ask-btn {
  margin-left: auto;
}

.docs-skeleton {
  padding: 8px 4px;
}

/* 本地缓存/旧数据刷新失败：持续可见的过期提示条 */
.docs-stale-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 8px 12px;
  margin-bottom: 10px;
  border: 1px solid var(--warning-border);
  border-radius: var(--radius-sm);
  background: var(--bg-card-2);
  font-size: var(--font-xs);
  color: var(--text-2);
}

.docs-stale-text {
  flex: 1 1 200px;
  min-width: 0;
}

/* 多选后的批量操作栏 */
.batch-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 8px 12px;
  margin-bottom: 10px;
  border-radius: var(--radius-sm);
  background: color-mix(in srgb, var(--el-color-primary) 8%, transparent);
}

.batch-bar .el-button + .el-button {
  margin-left: 0;
}

.batch-count {
  font-size: var(--font-xs);
  color: var(--text-2);
}

.batch-delete-text {
  margin: 0 0 10px;
  line-height: 1.6;
  color: var(--text-2);
}

/* 标签与分类管理 */
.manage-section {
  margin-bottom: 18px;
}

.manage-title {
  font-weight: 600;
  font-size: var(--font-sm);
  margin-bottom: 8px;
}

.manage-list {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.manage-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 6px 8px;
  border-radius: var(--radius-sm);
}

.manage-row:hover {
  background: var(--bg-hover);
}

.manage-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.manage-count {
  color: var(--text-3);
  font-size: var(--font-xs);
  flex-shrink: 0;
}

.manage-actions {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}

.manage-actions .el-button + .el-button {
  margin-left: 0;
}

.manage-empty {
  padding: 10px 8px;
  color: var(--text-3);
  font-size: var(--font-xs);
}

/* 文档列：名称 + 分类/标签一行，简介一行（超出省略） */
.doc-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  padding: 2px 0;
}

.doc-line {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.doc-name {
  color: var(--primary-text);
  cursor: pointer;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.doc-name:hover {
  text-decoration: underline;
}

/* 行内标签：点击即切换标签筛选 */
.doc-tag-chip {
  cursor: pointer;
}

.doc-tag-chip:hover {
  color: var(--primary-text);
  border-color: var(--el-color-primary);
}

.doc-desc {
  color: var(--text-3);
  font-size: var(--font-xs);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 操作列：预览 | 问此文档 | ⋯ 一行放下 */
:deep(.ops-cell .cell) {
  white-space: nowrap;
}

.more-btn {
  margin-left: 8px;
  padding: 0 4px;
  vertical-align: middle;
}

.row-busy {
  margin-right: 6px;
  color: var(--text-3);
  vertical-align: middle;
}

:deep(.menu-danger) {
  color: var(--danger-text);
}

/* 文档详情抽屉 */
.doc-detail {
  display: flex;
  flex-direction: column;
  gap: 22px;
}

.detail-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.detail-actions .el-button {
  margin-left: 0;
}

.detail-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.detail-label {
  font-size: var(--font-sm);
  font-weight: 600;
  color: var(--text-2);
}

.detail-desc {
  margin: 0;
  font-size: var(--font-sm);
  line-height: 1.75;
  color: var(--text-1);
  white-space: pre-wrap;
  word-break: break-word;
}

.detail-desc-empty {
  color: var(--text-3);
}

.detail-chips {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.detail-chips-ai {
  margin-top: 2px;
}

.detail-mini-label {
  font-size: var(--font-xs);
  color: var(--text-3);
}

.detail-ai-note {
  font-size: var(--font-xs);
  color: var(--text-3);
}

.detail-ai-error {
  color: var(--danger-text);
}

.detail-suggest {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 4px;
  padding: 8px 10px;
  border: 1px dashed var(--border);
  border-radius: var(--radius-sm);
}

.header-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.detail-meta {
  display: grid;
  grid-template-columns: 64px 1fr;
  gap: 8px 12px;
  margin: 0;
  font-size: var(--font-sm);
}

.detail-meta dt {
  color: var(--text-3);
}

.detail-meta dd {
  margin: 0;
  color: var(--text-1);
  word-break: break-all;
}

.no-category {
  color: var(--text-3);
  font-size: var(--font-xs);
}

.meta-file {
  font-size: var(--font-sm);
  color: var(--text-2);
  word-break: break-all;
}

.meta-field {
  width: 100%;
}

.meta-hint {
  margin-top: 4px;
  color: var(--text-3);
  font-size: var(--font-xs);
  line-height: 1.5;
}

/* 版本管理 / 查重提示 */
.versions-current {
  font-size: var(--font-sm);
  color: var(--text-2);
  background: var(--bg-hover, rgba(128, 128, 128, 0.06));
  border-radius: var(--radius-sm);
  padding: 8px 10px;
  margin-bottom: 10px;
}

.conflict-file {
  font-size: var(--font-sm);
  color: var(--text-2);
  margin-bottom: 8px;
  word-break: break-all;
}

.conflict-item {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 4px 0;
}

.conflict-msg {
  font-size: var(--font-sm);
  color: var(--text-2);
  line-height: 1.6;
}
/* 入场动效由路由过渡统一提供（App.vue 的 page 过渡），避免双重动画 */

/* 索引任务历史抽屉 */
.job-history-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 10px;
  font-size: var(--font-xs);
  color: var(--text-3);
}

.job-history-actions {
  display: flex;
  align-items: center;
  gap: 6px;
}

.job-history-actions .el-button + .el-button {
  margin-left: 0;
}

.job-history-kind {
  font-size: var(--font-sm);
  color: var(--text-1);
}

.job-history-sub {
  font-size: var(--font-2xs);
  color: var(--text-3);
  word-break: break-all;
}

.job-history-error {
  margin-top: 2px;
  font-size: var(--font-2xs);
  color: var(--el-color-danger, #c45656);
  word-break: break-all;
}

/* 文档列表空态 */
.docs-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  padding: 36px 16px 40px;
  color: var(--text-3);
}

.docs-empty-title {
  font-size: var(--font-base);
  font-weight: 600;
  color: var(--text-2);
}

.docs-empty-hint {
  max-width: 440px;
  font-size: var(--font-xs);
  line-height: 1.6;
}

.docs-empty .el-button {
  margin-top: 4px;
}

/* 检索测试抽屉 */
.search-scope-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 10px;
}

.search-scope-tip {
  color: var(--text-3);
  font-size: var(--font-xs);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}

.search-test-bar {
  display: flex;
  gap: 8px;
}

.search-test-bar .el-input {
  flex: 1;
}

.search-test-hint {
  margin: 8px 0 12px;
  color: var(--text-3);
  font-size: var(--font-xs);
  line-height: 1.6;
}

.search-test-results {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.search-result {
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-card-2);
}

.search-result-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 6px;
}

.search-result-source {
  font-size: var(--font-xs);
  color: var(--text-2);
  word-break: break-all;
}

.search-result-score {
  font-family: var(--font-mono);
  font-size: var(--font-2xs);
  color: var(--text-3);
}

.search-result-text {
  font-size: var(--font-xs);
  line-height: 1.7;
  color: var(--text-2);
  white-space: pre-wrap;
  word-break: break-word;
}

.search-test-empty {
  margin-top: 12px;
  color: var(--text-3);
  font-size: var(--font-xs);
}

/* ---------------- 相关文档 / 索引分布 / 智能标签 ---------------- */

.tags-row {
  display: flex;
  gap: 8px;
  width: 100%;
}

.tags-row .el-input {
  flex: 1;
}

.related-loading {
  padding: 12px 0;
  color: var(--text-2);
  font-size: var(--font-sm);
}

.related-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.related-item {
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
}

.related-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.related-name {
  color: var(--text-1);
  font-weight: 600;
  cursor: pointer;
}

.related-score {
  color: var(--text-2);
  font-size: var(--font-xs);
}

.related-snippet {
  margin-top: 6px;
  color: var(--text-2);
  font-size: var(--font-sm);
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
}

.related-actions {
  margin-top: 4px;
}

.search-result-highlight mark {
  background: var(--bg-active);
  color: var(--text-1);
  padding: 0 1px;
  border-radius: var(--radius-sm);
}

.search-result-highlight .highlight-gap {
  color: var(--text-3);
}

.stats-head {
  margin-bottom: 8px;
  color: var(--text-1);
  font-weight: 600;
}

.stats-sub {
  margin: 14px 0 6px;
  color: var(--text-2);
  font-size: var(--font-sm);
}

.stats-backends {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
</style>
