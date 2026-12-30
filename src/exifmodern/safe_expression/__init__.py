"""Compile and run the Perl expressions found in ExifTool's tag tables and options.

* :mod:`exifmodern.safe_expression.vm` has values as Perl prints them, and what ExifTool's
  expressions always find. ``table_engine/expressions.py`` compiles and runs them.
* ``_vendor/python_perl_tiny_vm`` is the VM itself, copied from its own repository by
  ``scripts/sync-perl-vm.py``. Do not edit it here.
"""
