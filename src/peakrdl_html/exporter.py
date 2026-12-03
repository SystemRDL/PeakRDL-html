import os
import re
import time
import json
import math
import shutil
import hashlib
import multiprocessing
import xml.dom.minidom
from collections import OrderedDict
from concurrent.futures import ProcessPoolExecutor
from typing import TYPE_CHECKING, cast

import jinja2 as jj
import markdown
from gitmetheurl import GitMeTheURL

from systemrdl.node import FieldNode, Node, RootNode, AddressableNode, RegNode
from systemrdl.node import RegfileNode, AddrmapNode, MemNode, SignalNode
from systemrdl import rdltypes
from systemrdl.source_ref import FileSourceRef, DetailedFileSourceRef

from .stringify import stringify_rdl_value
from .search_indexer import SearchIndexer
from .__about__ import __version__

if TYPE_CHECKING:
    from typing import Any, Optional, Tuple, List, Dict, Set, Union
    from systemrdl.source_ref import SourceRefBase

# RDLFormatCode tags whose expansion depends on the node they are rendered for.
# Text that contains none of these renders identically for every node, so its
# HTML can be cached and reused
_NODE_DEPENDENT_DESC_TAGS_RE = re.compile(r"\[(?:index|index_parent|name|instname)\]")

# Parallel page rendering is not worth the worker startup cost for small designs.
# Each worker is given at least this many pages
_MIN_PAGES_PER_WORKER = 64

class HTMLExporter:
    def __init__(self, **kwargs: 'Any') -> None:
        """
        Constructor for the HTML exporter class

        Parameters
        ----------
        markdown_inst: ``markdown.Markdown``
            Override the class instance of the Markdown processor.
            See the `Markdown module <https://python-markdown.github.io/reference/#Markdown>`_
            for more details.
        user_template_dir: str
            Path to a directory where user-defined template overrides are stored.
        user_static_dir: str
            Path to user-defined static content to copy to output directory.
        user_context: dict
            Additional context variables to load into the template namespace.
        show_signals: bool
            Show signal components. Default is False
        reverse_fields: bool
            (optional) Control whether register fields are displayed in reverse
            bit order (LSB to MSB). Default is False
        extra_doc_properties: List[str]
            List of properties to explicitly document.
            Nodes that have a property explicitly set will show its value in a
            table in the node's description.
            Use this to bring forward user-defined properties, or other built-in
            properties in your documentation.
        """
        self.output_dir = "" # type: str
        self.RALData = [] # type: List[Dict[str, Any]]
        self.RootNodeIds = [] # type: List[int]
        self.current_id = -1
        self.footer = "" # type: str
        self.title = "" # type: str
        self.home_url = None # type: Optional[str]
        self.skip_not_present = True
        self.reverse_fields = False
        self.current_top_node = None # type: AddrmapNode
        self._reset_caches()

        # List of pages to render: (page_id, node, children, top_node)
        # Only populated when rendering pages in parallel. top_node is stored
        # per page because an export can cover several top-level addrmaps, and
        # page UIDs are paths relative to that top
        self._pages = None # type: Optional[List[Tuple[int, Node, Dict[int, Node], AddrmapNode]]]

        self.user_static_dir = kwargs.pop("user_static_dir", None) # type: Optional[str]
        self.show_signals = kwargs.pop("show_signals", False)
        self.reverse_fields = kwargs.pop("reverse_fields", False)
        self.user_context = kwargs.pop("user_context", {})
        markdown_inst = kwargs.pop("markdown_inst", None) # type: Optional[markdown.Markdown]
        self.extra_properties = kwargs.pop("extra_doc_properties", []) # type: List[str]
        self.generate_source_links = kwargs.pop("generate_source_links", True)
        gmtu_translators = kwargs.pop("gitmetheurl_translators", None)
        user_template_dir = kwargs.pop("user_template_dir", None)

        # Check for stray kwargs
        if kwargs:
            raise TypeError("got an unexpected keyword argument '%s'" % list(kwargs.keys())[0])

        if markdown_inst is None:
            self.markdown_inst = markdown.Markdown(
                extensions = [
                    'extra',
                    'admonition',
                    'mdx_math',
                ],
                extension_configs={
                    'mdx_math':{
                        'add_preview': True,
                        'enable_dollar_delimiter': True,
                    }
                }
            )
        else:
            self.markdown_inst = markdown_inst

        if user_template_dir:
            loader = jj.ChoiceLoader([
                jj.FileSystemLoader(user_template_dir),
                jj.FileSystemLoader(os.path.join(os.path.dirname(__file__), "templates"))
            ]) # type: jj.BaseLoader
        else:
            loader = jj.FileSystemLoader(os.path.join(os.path.dirname(__file__), "templates"))

        self.jj_env = jj.Environment(
            loader=loader,
            autoescape=jj.select_autoescape(['html']),
            undefined=jj.StrictUndefined,
            # Load each template once instead of re-checking its file on every
            # page. Template edits made while this exporter exists are not seen
            auto_reload=False,
        )

        self.gmtu = GitMeTheURL(gmtu_translators)

        self.indexer = None # type: SearchIndexer


    def _reset_caches(self) -> None:
        # Rendered HTML, keyed by the RDL text it was rendered from
        self._md_desc_cache = {} # type: Dict[str, Optional[str]]
        self._enum_desc_cache = {} # type: Dict[str, str]
        self._html_name_cache = {} # type: Dict[str, Optional[str]]
        # Image source path to the path of its copy, relative to the output
        self._img_cache = {} # type: Dict[str, str]
        # Source files that GitMeTheURL could not make a link for
        self._source_info_failed_paths = set() # type: Set[str]


    def export(self, nodes: 'Union[Node, List[Node]]', output_dir: str, **kwargs: 'Dict[str, Any]') -> None:
        """
        Perform the export!

        Parameters
        ----------
        nodes: systemrdl.Node
            Top-level node to export. Can be the top-level `RootNode` or any
            internal `AddrmapNode`. Can also be a list of `RootNode` and any
            internal `AddrmapNode`.
        output_dir: str
            HTML output directory.
        footer: str
            (optional) Override footer text.
        title: str
            (optional) Override title text. If omitted or None, defaults to
            "<top node name> Reference".
        home_url: str
            (optional) If a URL is specified, adds a home button to return to a
            parent home page.
        skip_not_present: bool
            (optional) Control whether nodes with ispresent=false are generated.
            Default is True
        jobs: int
            (optional) Number of worker processes used to render pages.
            ``1`` renders serially in this process. ``0`` uses all available
            CPUs. Each worker needs extra memory, and 4 workers capture most of
            the speedup. Workers are forked, so use this from a single-threaded
            process. Small designs, and platforms without ``fork`` (Windows),
            are always rendered serially.
            Default is 1
        """

        # if not a list
        if not isinstance(nodes, list):
            nodes = [nodes]

        # If it is the root node, skip to top addrmap
        for i, node in enumerate(nodes):
            if isinstance(node, RootNode):
                nodes[i] = node.top

        self.footer = kwargs.pop("footer", "Generated by PeakRDL-html v%s" % __version__) # type: ignore
        title = cast('Optional[str]', kwargs.pop("title", None))
        if title is None:
            title = "%s Reference" % nodes[0].get_property("name")
        self.title = title
        self.home_url = kwargs.pop("home_url", None) # type: ignore
        self.skip_not_present = kwargs.pop("skip_not_present", True) # type: ignore
        jobs = resolve_jobs(kwargs.pop("jobs", 1)) # type: ignore

        # Check for stray kwargs
        if kwargs:
            raise TypeError("got an unexpected keyword argument '%s'" % list(kwargs.keys())[0])

        self.output_dir = output_dir
        self.RALData = []
        self.RootNodeIds = []
        self.current_id = -1
        self.indexer = SearchIndexer()
        self._reset_caches()
        # Serial exports render each page during traversal to keep memory flat.
        # Parallel exports collect the pages first and hand them out to workers
        self._pages = [] if jobs > 1 else None

        # Copy static files
        static_dir = os.path.join(os.path.dirname(__file__), "static")
        copy_recursive(static_dir, self.output_dir)
        if self.user_static_dir:
            copy_recursive(self.user_static_dir, self.output_dir)

        # Make sure output directory structure exists
        os.makedirs(self.output_dir, exist_ok=True)
        os.makedirs(os.path.join(self.output_dir, "content"), exist_ok=True)
        os.makedirs(os.path.join(self.output_dir, "search"), exist_ok=True)
        os.makedirs(os.path.join(self.output_dir, "data"), exist_ok=True)

        # Traverse trees
        for node in nodes:
            self.current_top_node = node
            if node.get_property('bridge'):
                node.env.msg.warning(
                    "HTML generator does not have proper support for bridge addmaps yet. The 'bridge' property will be ignored.",
                    node.property_src_ref.get('bridge', node.inst_src_ref)
                )
            self.visit_addressable_node(node)

        if self._pages is None:
            self._write_shared_files()
        else:
            self._write_pages_parallel(self._pages, jobs)
            self._pages = None


    def _write_shared_files(self) -> None:
        # Write out RALData and other data
        self.write_ral_data()

        # Write main index.html
        self.write_index_page()

        # Write search index
        self.indexer.write_index_js(os.path.join(self.output_dir, "search"))


    def _write_pages_parallel(self, pages: 'List[Tuple[int, Node, Dict[int, Node], AddrmapNode]]', jobs: int) -> None:
        n_workers = min(jobs, len(pages) // _MIN_PAGES_PER_WORKER)
        if n_workers <= 1:
            for page in pages:
                self._write_deferred_page(page)
            self._write_shared_files()
            return

        # Workers are forked so that they inherit the exporter and the design
        # tree without pickling them (same approach as Sphinx's parallel builds)
        with ProcessPoolExecutor(
            max_workers=n_workers,
            mp_context=multiprocessing.get_context("fork"),
            initializer=_page_worker_init,
            initargs=(self,),
        ) as pool:
            # Several chunks per worker to balance uneven page costs
            chunksize = math.ceil(len(pages) / (n_workers * 4))
            results = pool.map(_page_worker_write, range(len(pages)), chunksize=chunksize)
            # Overlap the remaining serial work with page rendering
            self._write_shared_files()
            # Wait for the workers. This re-raises any error from them
            for _ in results:
                pass


    def visit_addressable_node(self, node: AddressableNode, parent_id: 'Optional[int]'=None) -> int:
        self.current_id += 1
        this_id = self.current_id
        child_ids = [] # type: List[int]

        self.indexer.add_node(node, this_id)

        ral_entry = {
            'parent'    : parent_id,
            'children'  : child_ids,
            'name'      : node.inst_name,
            'offset'    : BigInt(node.raw_address_offset),
            'size'      : BigInt(node.size),
        }
        if node.array_dimensions:
            assert node.array_stride is not None
            ral_entry['dims'] = node.array_dimensions
            ral_entry['stride'] = BigInt(node.array_stride)
            ral_entry['idxs'] = [0] * len(node.array_dimensions)

        if isinstance(node, RegNode):
            ral_fields = []
            for i, field in enumerate(node.fields(skip_not_present=self.skip_not_present)):
                self.indexer.add_node(field, this_id, i)

                field_reset = field.get_property("reset", default=0)
                if isinstance(field_reset, Node):
                    # Reset value is a reference. Dynamic RAL data does not
                    # support this, so stuff a 0 in its place
                    field_reset = 0

                ral_field = {
                    'name' : field.inst_name,
                    'lsb'  : field.lsb,
                    'msb'  : field.msb,
                    'reset': BigInt(field_reset),
                    'disp' : 'H'
                }

                field_enum = field.get_property("encode")
                if field_enum is not None:
                    ral_field['encode'] = True
                    ral_field['disp'] = 'E'

                ral_fields.append(ral_field)

            ral_entry['fields'] = ral_fields

        # Insert entry now to ensure proper position in list
        self.RALData.append(ral_entry)

        # Insert root nodes to list
        if parent_id is None:
            self.RootNodeIds.append(this_id)

        # Recurse to children
        children = OrderedDict() # type: Dict[int, Node]
        for child in node.children(skip_not_present=self.skip_not_present):
            if not isinstance(child, AddressableNode):
                continue
            child_id = self.visit_addressable_node(child, this_id)
            child_ids.append(child_id)
            children[child_id] = child

        # Generate page for this node
        if self._pages is None:
            self.write_page(this_id, node, children)
        else:
            self._pages.append((this_id, node, children, self.current_top_node))

        return this_id


    def _write_deferred_page(self, page: 'Tuple[int, Node, Dict[int, Node], AddrmapNode]') -> None:
        this_id, node, children, top_node = page
        # get_node_uid() is relative to the top that owned this page at traversal time
        self.current_top_node = top_node
        self.write_page(this_id, node, children)


    def write_ral_data(self) -> None:
        N_RAL_NODES_PER_FILE = 16384
        n_files = math.ceil(len(self.RALData)/N_RAL_NODES_PER_FILE)

        # Write data index
        PageInfo = {
            "title" : self.title
        }
        path = os.path.join(self.output_dir, "data/data_index.js")
        with open(path, 'w', encoding='utf-8') as f:
            f.write("var N_RAL_FILES = %d;\n" % n_files)
            f.write("var N_RAL_NODES_PER_FILE = %d;\n" % N_RAL_NODES_PER_FILE)

            f.write("var RootNodeIds = ")
            f.write(PeakRDLJSEncoder(separators=(',', ':')).encode(self.RootNodeIds))
            f.write(";\n")

            f.write("var PageInfo = ")
            f.write(PeakRDLJSEncoder(separators=(',', ':')).encode(PageInfo))
            f.write(";\n")

        # Write RALData files
        for file_idx in range(n_files):
            start = file_idx * N_RAL_NODES_PER_FILE
            end = min((file_idx + 1) * N_RAL_NODES_PER_FILE, len(self.RALData))
            path = os.path.join(self.output_dir, "data/ral-data-%d.json" % file_idx)
            with open(path, 'w', encoding='utf-8') as f:
                f.write(PeakRDLJSEncoder(separators=(',', ':')).encode(self.RALData[start:end]))


    _template_map = {
        AddrmapNode : "addrmap.html",
        RegfileNode : "regfile.html",
        MemNode     : "mem.html",
        RegNode     : "reg.html",
    }

    def write_page(self, this_id: int, node: Node, children: 'Dict[int, Node]') -> None:

        def field_order(x):
            if not self.reverse_fields:
                return reversed(x)
            else:
                return x

        view_source_url, view_source_filename= self.get_view_source_info(node)
        context = {
            'this_id': this_id,
            'node' : node,
            'children' : children,
            'has_description' : has_description,
            'friendly_access' : friendly_access,
            'has_enum_encoding' : has_enum_encoding,
            'get_enum_desc': self.get_enum_html_desc,
            'get_node_desc': self.get_node_html_desc,
            'get_node_name': self.get_node_html_name,
            'get_child_addr_digits': self.get_child_addr_digits,
            'show_signals': self.show_signals,
            'has_extra_property_doc': self.has_extra_property_doc,
            'extra_properties': self.extra_properties,
            'stringify_rdl_value': stringify_rdl_value,
            'SignalNode' : SignalNode,
            'FieldNode': FieldNode,
            'AddressableNode': AddressableNode,
            'PropertyReference': rdltypes.PropertyReference,
            'reversed': field_order,
            'isinstance': isinstance,
            'list': list,
            'view_source_url': view_source_url,
            'view_source_filename': view_source_filename,
            'reg_fields_are_low_to_high': reg_fields_are_low_to_high,
            'skip_not_present': self.skip_not_present,
            'highest_fields_first': not self.reverse_fields
        }
        context.update(self.user_context)

        uid = self.get_node_uid(node)

        template = self.jj_env.get_template(self._template_map[type(node)])
        output_path = os.path.join(self.output_dir, "content", "%s.html" % uid)
        # One write. Streaming the template writes thousands of tiny chunks
        with open(output_path, 'wb') as f:
            f.write(template.render(context).encode('utf-8'))


    def write_index_page(self) -> None:
        context = {
            'title': self.title,
            'footer_text': self.footer,
            'home_url': self.home_url,
            # propagate build timestamp to some URLs to force cache invalidation when rebuilt
            'build_ts': int(time.time()),
            'version': __version__,
        }
        context.update(self.user_context)

        template = self.jj_env.get_template("index.html")
        stream = template.stream(context)
        output_path = os.path.join(self.output_dir, "index.html")
        stream.dump(output_path)


    def get_child_addr_digits(self, node: AddressableNode) -> int:
        return math.ceil(math.log2(node.size) / 4)


    def get_node_html_desc(self, node: Node, increment_heading: int=0) -> 'Optional[str]':
        """
        Wrapper function to get HTML description
        If no description, returns None

        Performs the following transformations on top of the built-in HTML desc
        output:
        - Increment any heading tags
        - Transform img paths that point to local files. Copy referenced image to output
        """

        desc_str = node.get_property('desc')
        if desc_str is None:
            return None

        if _NODE_DEPENDENT_DESC_TAGS_RE.search(desc_str):
            desc = node.get_html_desc(self.markdown_inst)
        else:
            # Many nodes share the same description text. Markdown conversion
            # is costly, so only do it once per unique text
            desc = self._md_desc_cache.get(desc_str)
            if desc is None:
                desc = node.get_html_desc(self.markdown_inst)
                self._md_desc_cache[desc_str] = desc
        if desc is None:
            return desc

        # Keep HTML semantically correct by promoting heading tags if desc ends
        # up as a child of existing headings.
        if increment_heading > 0:
            def heading_replace_callback(m: 're.Match') -> str:
                new_heading = "<%sh%d>" % (
                    m.group(1),
                    min(int(m.group(2)) + increment_heading, 6)
                )
                return new_heading
            desc = re.sub(r'<(/?)[hH](\d)>', heading_replace_callback, desc)

        # Transform image references
        # If an img reference points to a file on the local filesystem, then
        # copy it to the output and transform the reference
        if increment_heading > 0:
            def img_transform_callback(m: 're.Match') -> str:
                dom = xml.dom.minidom.parseString(m.group(0))
                img_src = dom.childNodes[0].attributes["src"].value

                if os.path.isabs(img_src):
                    # Absolute local path, or root URL
                    pass
                elif re.match(r'(https?|file)://', img_src):
                    # Absolute URL
                    pass
                else:
                    # Looks like a relative path
                    # See if it points to something relative to the source file
                    path = self.try_resolve_rel_path(node.def_src_ref, img_src)
                    if path is not None:
                        img_src = path

                # Many nodes can share an image. Only copy it once
                new_src = self._img_cache.get(img_src)
                if new_src is None and os.path.exists(img_src):
                    with open(img_src, 'rb') as f:
                        md5 = hashlib.md5(f.read()).hexdigest()
                    new_src = os.path.join("content", "%s_%s" % (md5[0:8], os.path.basename(img_src)))
                    shutil.copyfile(img_src, os.path.join(self.output_dir, new_src))
                    self._img_cache[img_src] = new_src
                if new_src is not None:
                    dom.childNodes[0].attributes["src"].value = new_src
                    return dom.childNodes[0].toxml()

                return m.group(0)

            desc = re.sub(r'<\s*img.*/>', img_transform_callback, desc)
        return desc


    def get_node_html_name(self, node: Node) -> 'Optional[str]':
        """
        Cached equivalent of ``node.get_html_name()``
        """
        name_str = node.get_property('name', default=None)
        # [instname] is the only node-dependent tag that is expanded in names
        if name_str is None or "[instname]" in name_str:
            return node.get_html_name()

        name = self._html_name_cache.get(name_str)
        if name is None:
            name = node.get_html_name()
            self._html_name_cache[name_str] = name
        return name


    def get_enum_html_desc(self, enum_member) -> str: # type: ignore
        desc_str = enum_member.rdl_desc
        if desc_str is None:
            return ""

        # Enum descriptions are rendered without a node, so their HTML only
        # depends on the text
        s = self._enum_desc_cache.get(desc_str)
        if s is None:
            s = enum_member.get_html_desc(self.markdown_inst) or ""
            self._enum_desc_cache[desc_str] = s
        return s


    def try_resolve_rel_path(self, src_ref: 'Optional[SourceRefBase]', relpath: str) -> 'Optional[str]':
        """
        Test if the source reference's base path + the relpath points to a file
        If it works, returns the new path.
        If not, return None
        """

        if not isinstance(src_ref, FileSourceRef):
            return None

        path = os.path.join(os.path.dirname(src_ref.path), relpath)
        if not os.path.exists(path):
            return None

        return path


    def has_extra_property_doc(self, node: Node) -> bool:
        """
        Returns True if node has a property set that is to be explicitly
        documented.
        """
        for prop in self.extra_properties:
            if prop in node.list_properties():
                return True
        return False

    def get_view_source_info(self, node: Node) -> 'Tuple[Optional[str], Optional[str]]':
        """
        Attempt to derive the node definition's source code sharelink using
        GitMeTheURL.

        Returns None if not found
        """
        if not self.generate_source_links:
            return None, None

        src_ref = node.def_src_ref or node.inst_src_ref
        if isinstance(src_ref, DetailedFileSourceRef):
            path = src_ref.path
            line = src_ref.line
        elif isinstance(src_ref, FileSourceRef):
            path = src_ref.path
            line = None
        else:
            return None, None

        # resolve any symlinks to ensure true git path
        path = os.path.realpath(path)
        if path in self._source_info_failed_paths:
            return None, None

        try:
            return (self.gmtu.get_source_url(path, line), os.path.basename(path))
        except Exception: # pylint: disable=broad-except
            # GitMeTheURL does not remember failures. They depend on the file
            # (not in a repo, unknown remote), so do not retry for every node
            self._source_info_failed_paths.add(path)
            return None, None

    def get_node_uid(self, node: Node) -> str:
        """
        Returns the node's UID string
        """
        node_path = node.get_rel_path(self.current_top_node.parent, array_suffix="", empty_array_suffix="")
        path_hash = hashlib.sha1(node_path.encode('utf-8')).hexdigest()
        return path_hash


def has_description(node: Node) -> bool:
    """
    Test if node has a description defined
    """
    return "desc" in node.list_properties()

def friendly_access(obj: 'Any') -> str:
    """
    Convert access types into a human-friendly string
    """
    lut = {
        rdltypes.AccessType.na      : "Not Accessible",
        rdltypes.AccessType.rw      : "Readable and Writable",
        rdltypes.AccessType.r       : "Read-only",
        rdltypes.AccessType.w       : "Write-only",
        rdltypes.AccessType.rw1     : "Readable. Writable once.",
        rdltypes.AccessType.w1      : "Writable once",
        rdltypes.OnReadType.rclr    : "Clear on read",
        rdltypes.OnReadType.rset    : "Set on read",
        rdltypes.OnWriteType.woset  : "Bitwise write 1 to set",
        rdltypes.OnWriteType.woclr  : "Bitwise write 1 to clear",
        rdltypes.OnWriteType.wot    : "Bitwise write 1 to toggle",
        rdltypes.OnWriteType.wzs    : "Bitwise write 0 to set",
        rdltypes.OnWriteType.wzc    : "Bitwise write 0 to clear",
        rdltypes.OnWriteType.wzt    : "Bitwise write 0 to toggle",
        rdltypes.OnWriteType.wclr   : "Clear on write",
        rdltypes.OnWriteType.wset   : "Set on write",
    }
    return lut.get(obj, "")


def has_enum_encoding(field: FieldNode) -> bool:
    """
    Test if field is encoded with an enum
    """
    return "encode" in field.list_properties()


def reg_fields_are_low_to_high(node: RegNode) -> bool:
    for field in node.fields():
        if field.msb < field.lsb:
            return True
    return False

def copy_recursive(src: str, dst: str) -> None:
    """
    distutils.dir_util.copy_tree is deprecated, and shutil.copytree does not have
    the dirs_exist_ok option until py3.8.
    Implement an equivalent
    """
    os.makedirs(dst, exist_ok=True)

    for entry in os.listdir(src):
        spath = os.path.join(src, entry)
        dpath = os.path.join(dst, entry)
        if os.path.isdir(spath):
            copy_recursive(spath, dpath)
        else:
            shutil.copyfile(spath, dpath)


class BigInt:
    def __init__(self, v: int):
        self.v = v

class PeakRDLJSEncoder(json.JSONEncoder):
    def default(self, o: 'Any') -> str: # pylint: disable=method-hidden
        if isinstance(o, BigInt):
            # store bigInt integers as hex string. JS will convert to bigInt objects post-load.
            return "%x" % o.v
        else:
            return super().default(o)


def resolve_jobs(jobs: int) -> int:
    """
    Resolve a requested job count into an actual number of worker processes
    0 selects all CPUs available to this process
    """
    if jobs < 0:
        raise ValueError("jobs must be >= 0, got %d" % jobs)
    if "fork" not in multiprocessing.get_all_start_methods():
        # Workers have to inherit the design by forking
        return 1
    if jobs == 0:
        if hasattr(os, "sched_getaffinity"):
            return len(os.sched_getaffinity(0))
        return os.cpu_count() or 1
    return jobs


# Exporter instance used by a page-rendering worker process
_worker_exporter = None # type: Optional[HTMLExporter]

def _page_worker_init(exporter: HTMLExporter) -> None:
    global _worker_exporter # pylint: disable=global-statement
    _worker_exporter = exporter

def _page_worker_write(page_idx: int) -> None:
    exporter = _worker_exporter
    assert exporter is not None and exporter._pages is not None
    exporter._write_deferred_page(exporter._pages[page_idx])
