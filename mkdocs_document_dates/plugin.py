import yaml
import shutil
import logging
from jinja2 import ChoiceLoader, FileSystemLoader
from datetime import datetime, timezone
from pathlib import Path
from mkdocs.plugins import BasePlugin, event_priority
from mkdocs.config import config_options
from mkdocs.structure.pages import Page
from mkdocs.utils import get_relative_url
from urllib.parse import urlparse
from babel.core import default_locale
from babel.dates import format_datetime
from .utils import compile_exclude_patterns, is_excluded, get_recently_updated_files, load_dates_and_authors, DEFAULT_WPM, DEFAULT_WPM_CJK

logger = logging.getLogger("mkdocs.plugins.document_dates")
logger.setLevel(logging.WARNING)  # DEBUG, INFO, WARNING, ERROR, CRITICAL


class Author:
    def __init__(self, name="", email="", avatar="", url="", description="", **kwargs):
        self.name = name
        self.email = email
        self.avatar = avatar
        self.url = url
        self.description = description
        for k, v in kwargs.items():
            setattr(self, k, v)


class DocumentDatesPlugin(BasePlugin):
    config_scheme = (
        ('type', config_options.Type(str, default='date')),
        ('locale', config_options.Type(str, default='')),
        ('timezone', config_options.Type(str, default='')),
        ('date_format', config_options.Type(str, default='%Y-%m-%d')),
        ('time_format', config_options.Type(str, default='%H:%M:%S')),
        ('position', config_options.Type(str, default='top')),
        ('exclude', config_options.Type(list, default=[])),
        ('created_field_names', config_options.Type(list, default=['created', 'date'])),
        ('updated_field_names', config_options.Type(list, default=['updated', 'modified'])),
        ('show_created', config_options.Type(bool, default=True)),
        ('show_updated', config_options.Type(bool, default=True)),
        ('show_author', config_options.Choice((True, False, 'text'), default=True)),
        ('readtime_wpm', config_options.Type(int, default=DEFAULT_WPM)),
        ('readtime_wpm_cjk', config_options.Type(int, default=DEFAULT_WPM_CJK)),
        ('recently-updated', config_options.Type((dict, bool), default={}))
    )

    def __init__(self):
        super().__init__()

        self.data_cached = {}
        self.authors_yml = {}
        self.recent_docs_html = None
        self.recent_enable = False
        self._exclude_patterns = []
        self.tz = None

    def _resolve_timezone(self, name: str):
        """解析配置的时区名，留空则回退到构建机器的本地时区（保持旧行为）

        这个时区同时承担两个角色：
          1. 把 git 的时间戳（绝对时刻）落地成"哪一天"
          2. 解释 Front Matter 中不带时区的时间（视作作者所在时区）
        显式写了时区的 Front Matter 值不受影响，以它自己的为准。
        """
        local_tz = datetime.now().astimezone().tzinfo
        if not name:
            return local_tz
        try:
            # zoneinfo 返回的 tzinfo 可安全用于 replace()，优先使用
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:
            try:
                from babel.dates import get_timezone
                return get_timezone(name)
            except Exception as e:
                logger.warning(f"Unknown timezone '{name}', falling back to local timezone: {e}")
                return local_tz

    def on_config(self, config):
        docs_dir_path = Path(config.docs_dir)
        self.tz = self._resolve_timezone(self.config['timezone'])

        # 加载 author 配置
        authors_file = None
        for name in ('authors.yml', 'authors.yaml'):
            candidate = docs_dir_path / name
            if candidate.exists():
                authors_file = candidate
                break

        if authors_file is None:
            try:
                blog_config = config.plugins.get(f"{config.theme.name}/blog").config
                authors_file_resolved = blog_config.authors_file.format(blog=blog_config.blog_dir)
                authors_file = docs_dir_path / authors_file_resolved
            except Exception:
                pass

        if authors_file:
            self._load_authors_from_yaml(authors_file)

        # 添加离线 Google Fonts Icons, https://fonts.google.com/icons
        # material_icons_url = 'https://fonts.googleapis.com/icon?family=Material+Icons'
        material_icons_url = 'assets/document_dates/fonts/material-icons.css'
        config['extra_css'].append(material_icons_url)

        # 添加 timeago.js
        # https://cdn.jsdelivr.net/npm/timeago.js@4.0.2/dist/timeago.min.js
        # https://cdnjs.cloudflare.com/ajax/libs/timeago.js/4.0.2/timeago.full.min.js
        if self.config['type'] == 'timeago':
            scripts = config.get('extra_javascript') or []
            has_timeago = any(
                str(item).endswith('timeago.min.js') or str(item).endswith('timeago.full.min.js')
                for item in scripts
            )
            if not has_timeago:
                scripts.insert(0, 'assets/document_dates/core/timeago.min.js')
            config['extra_javascript'] = scripts

        """
        Tippy.js, for Tooltip
        # core
            https://unpkg.com/@popperjs/core@2/dist/umd/popper.min.js
            https://unpkg.com/tippy.js@6/dist/tippy.umd.min.js
            https://unpkg.com/tippy.js@6/dist/tippy.css
        # animations
            https://unpkg.com/tippy.js@6/animations/scale.css
        # animations: Material filling effect
            https://unpkg.com/tippy.js@6/dist/backdrop.css
            https://unpkg.com/tippy.js@6/animations/shift-away.css
        # themes
            https://unpkg.com/tippy.js@6/themes/light.css
            https://unpkg.com/tippy.js@6/themes/material.css
        """
        # 添加 Tippy CSS 文件
        tippy_css_dir = Path(__file__).parent / 'static' / 'tippy'
        for css_file in tippy_css_dir.glob('*.css'):
            config['extra_css'].append(f'assets/document_dates/tippy/{css_file.name}')

        # User override config
        override_dir = docs_dir_path / 'assets' / 'document_dates'
        override_css = override_dir / 'config.css'
        override_js = override_dir / 'config.js'

        # Plugin CSS
        config['extra_css'].append('assets/document_dates/core/core.css')

        # 用户 override CSS（可选）
        if override_css.exists():
            config['extra_css'].append('assets/document_dates/config.css')

        # 按顺序添加 Tippy JS 文件
        js_core_files = ['popper.min.js', 'tippy.umd.min.js']
        for js_file in js_core_files:
            config['extra_javascript'].append(f'assets/document_dates/tippy/{js_file}')

        # Shared text-avatar helper must be available before the core runtime.
        avatar_script = 'assets/document_dates/core/avatar.js'
        if not any(str(item) == avatar_script for item in config['extra_javascript']):
            config['extra_javascript'].append(avatar_script)

        # Plugin JS
        config['extra_javascript'].extend([
            'assets/document_dates/core/md5.min.js',
            'assets/document_dates/core/default.config.js',
        ])

        # 用户 override JS（可选）
        if override_js.exists():
            config['extra_javascript'].append('assets/document_dates/config.js')

        # core runtime
        config['extra_javascript'].extend([
            'assets/document_dates/core/utils.js',
            'assets/document_dates/core/core.js'
        ])

        self._exclude_patterns = compile_exclude_patterns(self.config['exclude'])

        return config

    @event_priority(50)
    def on_files(self, files, config):
        self.data_cached = load_dates_and_authors(Path(config.docs_dir), files)

        # 缓存里是 UTC，统一转成配置的时区。
        # data_cached 是对外的日期 API（例如 MaterialX 的 blog 插件会直接读它来定
        # 文章日期），转换只改变呈现方式、不改变绝对时刻，排序与比较都不受影响。
        if self.tz:
            for info in self.data_cached.values():
                for key in ('created', 'updated'):
                    value = info.get(key)
                    if isinstance(value, datetime):
                        info[key] = value.astimezone(self.tz)

        return files

    @event_priority(50)
    def on_page_markdown(self, markdown, page: Page, config, files):
        # 获取相对路径，src_uri 总是以"/"分隔
        rel_path = getattr(page.file, 'src_uri')

        # 优先获取 page.meta 中的数据
        created = self._load_meta_date(page.meta, self.config['created_field_names'])
        updated = self._load_meta_date(page.meta, self.config['updated_field_names'])
        authors = self._load_meta_author(page.meta, page.url)

        # 如果 meta 数据存在，则存储
        cache = self.data_cached.setdefault(rel_path, {})
        if created:
            cache['created'] = created
        else:
            created = cache.get('created')

        if updated:
            cache['updated'] = updated
        else:
            updated = cache.get('updated')

        if not authors:
            authors = self._load_author_cached(rel_path, page, config)

        # 注入数据到模板 (utc datetime -> configured timezone)
        page.meta["document_dates"] = {
            "dates": {
                "created": created.astimezone(self.tz).isoformat() if created else None,
                "updated": updated.astimezone(self.tz).isoformat() if updated else None,
            },
            "authors": authors
        }

        # 检查是否需要排除
        if is_excluded(rel_path, self._exclude_patterns):
            return markdown

        # 增强鲁棒性，碰到异常数据提前返回
        if not created or not updated:
            return markdown

        # 生成日期和作者信息 HTML
        info_html = self._generate_html_info(page.meta, created, updated, authors)

        # 将信息写入 markdown
        return self._insert_date_info(markdown, info_html)

    @event_priority(50)
    def on_env(self, env, config, files):
        recently_updated_config = self.config.get('recently-updated')
        if recently_updated_config:
            self.recent_enable = True

        # 兼容 true 配置
        if recently_updated_config is True:
            recently_updated_config = {}

        # 获取配置
        exclude_list = recently_updated_config.get('exclude', [])
        limit = recently_updated_config.get('limit', 10)

        # 获取站点 URL 路径前缀
        site_url = config.get("site_url") or ""
        base_path = urlparse(site_url).path.rstrip("/")
        prefix = f"{base_path}/" if base_path else "/"

        # 获取阅读速度 WPM 配置
        wpm = self.config.get('readtime_wpm', DEFAULT_WPM)
        wpm_cjk = self.config.get('readtime_wpm_cjk', DEFAULT_WPM_CJK)

        # 获取最近更新的文档数据
        recent_exclude_patterns = compile_exclude_patterns(exclude_list)
        recently_updated_docs = get_recently_updated_files(self.data_cached, files, recent_exclude_patterns, limit, self.recent_enable, prefix, wpm, wpm_cjk, self.tz)

        # 将数据注入到 config['extra'] 中供全局访问
        if not config.get('extra', {}).get("recently_updated_docs", {}):
            config['extra']['recently_updated_docs'] = recently_updated_docs

        # 渲染HTML
        if self.recent_enable:
            # 摘要行数的动态配置
            summary = recently_updated_config.get("summary_lines", {})
            summary_lines = {
                "grid": summary.get("grid", 4),
                "detail": summary.get("detail", 6),
            }

            self.recent_docs_html = self._render_recently_updated_html(env, config, recently_updated_docs, summary_lines)

        return env

    @event_priority(50)
    def on_post_page(self, output, page, config):
        if self.recent_enable and '\n<!-- RECENTLY_UPDATED_DOCS -->' in output:
            output = output.replace('\n<!-- RECENTLY_UPDATED_DOCS -->', self.recent_docs_html or '')

        return output

    def on_post_build(self, config):
        site_dest_dir = Path(config['site_dir']) / 'assets' / 'document_dates'
        for dir_name in ['tippy', 'core', 'fonts']:
            source_dir = Path(__file__).parent / 'static' / dir_name
            target_dir = site_dest_dir / dir_name
            # shutil.copytree(source_dir, target_dir, dirs_exist_ok=True)
            target_dir.mkdir(parents=True, exist_ok=True)
            for item in source_dir.iterdir():
                if item.is_file():
                    shutil.copy2(item, target_dir / item.name)


    def _load_authors_from_yaml(self, file_path: Path):
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                data = yaml.safe_load(f)
            for key, info in (data or {}).get('authors', {}).items():
                author_obj = Author(**info)
                self.authors_yml[key] = author_obj
                if author_obj.name and author_obj.name not in self.authors_yml:
                    self.authors_yml[author_obj.name] = author_obj
                if author_obj.email and author_obj.email not in self.authors_yml:
                    self.authors_yml[author_obj.email] = author_obj
        except Exception as e:
            logger.info(f"Error parsing .authors.yml: {e}")

    def _render_recently_updated_html(self, env, config, recently_updated_data, summary_lines):
        # 设置模板加载器
        template_path = Path(__file__).parent / 'static' / 'templates'
        env.loader = ChoiceLoader([
            FileSystemLoader(str(template_path)),
            env.loader
        ])

        # 用于模板的安全阀
        try:
            env.get_template("partials/language.html")
            env.globals["HAS_LANGUAGE_TEMPLATE"] = True
        except Exception:
            env.globals["HAS_LANGUAGE_TEMPLATE"] = False

        # 获取模板并渲染
        template = env.get_template("recently_updated_group.html")
        return template.render(
            recent_docs=recently_updated_data,
            summary_lines=summary_lines,
            config=config
        )


    def _load_meta_date(self, meta, field_names):
        for field in field_names:
            if field in meta:
                try:
                    # 移除首尾可能存在的单双引号
                    date_str = str(meta[field]).strip("'\"")
                    dt = datetime.fromisoformat(date_str)
                    # 没写时区就按配置的时区解释（即作者所在时区），再转 UTC；
                    # 显式写了时区的以它自己的为准
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=self.tz or datetime.now().astimezone().tzinfo)
                    return dt.astimezone(timezone.utc)
                    # return datetime.fromisoformat(date_str).astimezone()
                except Exception:
                    continue
        return None

    def _load_author_cached(self, rel_path, page, config):
        # 1. git author
        authors_list = self.data_cached.get(rel_path, {}).get('authors', None)
        if authors_list:
            authors = []
            seen_names = set()
            for data in authors_list:
                full_author = self.authors_yml.get(data.get('name')) or self.authors_yml.get(data.get('email'))
                if full_author:
                    if getattr(full_author, 'ignore', False) or getattr(full_author, 'exclude', False) or getattr(full_author, 'hidden', False):
                        continue
                    repaired = self._repair_author(full_author, page.url)
                    if repaired.name not in seen_names:
                        seen_names.add(repaired.name)
                        authors.append(repaired)
                else:
                    if data.get('name') not in seen_names:
                        seen_names.add(data.get('name'))
                        authors.append(Author(**data))
            return authors

        # 2. site_author 或 PC username
        name = config.get('site_author') or Path.home().name
        full_author = self.authors_yml.get(name)
        if full_author:
            if getattr(full_author, 'ignore', False) or getattr(full_author, 'exclude', False) or getattr(full_author, 'hidden', False):
                return []
            return [self._repair_author(full_author, page.url)]
        else:
            return [Author(name=name)]
    def _load_meta_author(self, meta, page_url):
        try:
            # 匹配 authors 数组
            author_objs = []
            authors_data = meta.get('authors')
            for key in authors_data or []:
                full_author = self.authors_yml.get(key)
                if full_author:
                    author_objs.append(self._repair_author(full_author, page_url))
                else:
                    author_objs.append(Author(name=str(key)))
            if author_objs:
                return author_objs

            # 匹配独立字段: name, email
            name = meta.get('name')
            email = meta.get('email')
            if name or email:
                if not name and email:
                    name = email.partition('@')[0]
                full_author = self.authors_yml.get(name)
                if full_author:
                    return [self._repair_author(full_author, page_url)]
                else:
                    return [Author(name=name, email=email)]
        except Exception as e:
            logger.warning(f"Error processing author meta: {e}")
        return None

    def _repair_author(self, author: Author, page_url: str) -> Author:
        try:
            if not author.avatar:
                return author
            parsed = urlparse(author.avatar)
            if parsed.scheme or author.avatar.startswith('//'):
                return author
            # 处理本地路径（相对路径 & 绝对路径）
            avatar = get_relative_url(author.avatar.lstrip('/'), page_url or '')
            return Author(**{**vars(author), 'avatar': avatar})
        except Exception:
            return author


    def _formatting_date(self, date: datetime):
        # 空配置表示自动检测系统 locale；若运行环境未设置 locale，则回退到英语。
        locale = (self.config.get('locale') or '').strip()
        locale = locale or default_locale('LC_TIME') or 'en'

        # 兼容旧 strftime 配置，转换为 Babel/ICU 格式
        date_format = (
            self.config['date_format']
            .replace('%Y', 'yyyy')
            .replace('%y', 'yy')
            .replace('%m', 'MM')
            .replace('%d', 'dd')
            .replace('%B', 'MMMM')
            .replace('%b', 'MMM')
        )

        time_format = (
            self.config['time_format']
            .replace('%H', 'HH')
            .replace('%I', 'hh')
            .replace('%M', 'mm')
            .replace('%S', 'ss')
            .replace('%p', 'a')
        )

        if self.config['type'] == 'datetime':
            fmt = f"{date_format} {time_format}"
        else:
            fmt = date_format

        return format_datetime(
            date,
            format=fmt,
            tzinfo=self.tz,
            locale=locale
        )

    def _generate_html_info(self, meta, created: datetime, updated: datetime, authors=None):
        try:
            show_created = self.config['show_created'] and meta.get('show_created') is not False
            show_updated = self.config['show_updated'] and meta.get('show_updated') is not False
            show_author  = self.config['show_author']  and meta.get('show_author')  is not False

            show_dates = show_created or show_updated
            show_plugin = show_dates or show_author
            if not show_plugin:
                return ""

            # 构建插件骨架 HTML
            html_parts = []
            position_class = 'document-dates-top' if self.config['position'] == 'top' else 'document-dates-bottom'
            html_parts.append(f"<div class='document-dates-plugin-wrapper {position_class}'>")
            # 前端 locale 留给浏览器语言回退逻辑；这里只传递用户显式配置。
            html_parts.append(f"<div class='document-dates-plugin' locale='{self.config['locale']}'>")

            def build_time_icon(time_obj: datetime, icon: str):
                formatted = self._formatting_date(time_obj)
                return (
                    f"<span class='dd-item' data-tippy-content data-tippy-raw='{formatted}'>"
                    f"<span class='material-icons' data-icon='{icon}'></span>"
                    f"<time datetime='{time_obj.astimezone(self.tz).isoformat()}'>{formatted}</time>"
                    f"</span>"
                )

            # 构建日期
            if show_dates:
                html_parts.append("<div class='dd-left'>")
            if show_created:
                html_parts.append(build_time_icon(created, 'doc_created'))
            if show_updated:
                html_parts.append(build_time_icon(updated, 'doc_updated'))
            if show_dates:
                html_parts.append("</div>")

            # 构建作者
            if show_author and authors:
                def get_author_tooltip(author):
                    if author.url:
                        return f'<a href="{author.url}" target="_blank">{author.name}</a>'
                    elif author.email:
                        return f'<a href="mailto:{author.email}">{author.name}</a>'
                    return author.name

                if show_dates:
                    html_parts.append("<div class='dd-right'>")
                else:
                    html_parts.append("<div class='dd-right dd-right-start'>")
                icon = 'doc_author' if len(authors) == 1 else 'doc_authors'
                html_parts.append(f"<span class='material-icons' data-icon='{icon}'></span>")
                html_parts.append("<div class='author-group'>")
                show_text = self.config['show_author'] == 'text' or meta.get('show_author') == 'text'
                if show_text:
                    # 显示文本模式
                    for index, author in enumerate(authors):
                        if index > 0:
                            html_parts.append(",&nbsp;&nbsp;")
                        tooltip = get_author_tooltip(author)
                        html_parts.append(f"<span class='text-wrapper' data-tippy-content data-tippy-raw='{ tooltip }'>{ tooltip }</span>")
                else:
                    # 显示头像模式（默认）
                    for author in authors:
                        tooltip = get_author_tooltip(author)
                        html_parts.append(
                            f"<div class='avatar-wrapper' data-name='{author.name}' data-tippy-content data-tippy-raw='{tooltip}'>"
                            f"<span class='avatar-text'></span>"
                            f"<img class='avatar' data-src='{author.avatar}' data-email='{author.email}' />"
                            f"</div>"
                        )
                html_parts.append("</div>")
                html_parts.append("</div>")

            html_parts.append("</div></div>")
            return ''.join(html_parts)

        except Exception as e:
            logger.warning(f"Error generating HTML info: {e}")
            return ""


    def _insert_date_info(self, markdown: str, date_info: str):
        if not date_info:
            return markdown
        if self.config['position'] == 'top':
            first_line, insert_pos = self._find_markdown_body_start(markdown)
            if first_line.startswith(('# ', '<h1')):
                return markdown[:insert_pos] + '\n' + date_info + '\n' + markdown[insert_pos:]
            else:
                return f"{date_info}\n{markdown}"
        return f"{markdown}\n\n{date_info}"

    def _find_markdown_body_start(self, text: str):
        pos = 0
        length = len(text)
        in_comment = False
        WHITESPACE = {' ', '\t', '\r', '\n'}

        while pos < length:
            next_newline = text.find('\n', pos)
            if next_newline == -1:
                next_newline = length

            start = pos
            while start < next_newline and text[start] in WHITESPACE:
                start += 1

            if start < next_newline:
                if not in_comment:
                    if text.startswith('<!--', start):
                        in_comment = True
                        start += 4
                
                if in_comment:
                    comment_end = text.find('-->', start, next_newline)
                    if comment_end != -1:
                        in_comment = False
                        pos = comment_end + 3
                        continue
                    pos = next_newline + 1
                    continue

                # 找到正文行
                return text[start:next_newline], next_newline + 1 if next_newline < length else length

            pos = next_newline + 1

        return '', length
