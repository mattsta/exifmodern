"""Write metadata as ExifTool does, with what its tag tables say about writing.

New values are set first (``new_values.py``), as ExifTool's SetNewValue does: that decides which
tags of which groups they are for, and turns what people write into what a file has. Then a file
is written with them: the writer of its type copies it, and changes the directories in it that
have new values.
"""
