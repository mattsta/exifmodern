"""Read metadata with ExifTool's own tag tables.

The tables in ``data/tag_tables`` are exported from ExifTool by
``perl/export_tag_tables.pl``. They say where values are, when a tag applies and how to
print it, and most of that logic is small Perl expressions that the bundled VM runs.
"""
