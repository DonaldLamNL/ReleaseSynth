def test_github_metadata_shapes_the_api_answer_like_a_pool_row():
    from ingest.chain.collect.repos import github_metadata

    class Client:
        def rest_json(self, path):
            assert path == '/repos/numpy/numpy'
            return {'topics': ['numpy', 'python'], 'stargazers_count': 30000, 'license': {'key': 'bsd-3-clause'},
                    'pushed_at': '2026-09-01T00:00:00Z', 'language': 'Python'}

    assert github_metadata(Client(), 'numpy/numpy') == {'topics': ['numpy', 'python'], 'stars': 30000, 'license': 'bsd-3-clause',
                                                        'pushed_at': '2026-09-01T00:00:00Z', 'language': 'python'}   # GitHub's name, lower-cased

    class Missing:
        def rest_json(self, path):
            return None
    assert github_metadata(Missing(), 'gone/repo') is None


def test_github_metadata_labels_the_language_as_github_names_it():
    from ingest.chain.collect.repos import github_metadata

    class Client:
        def rest_json(self, path, params=None):
            return {'topics': ['agents'], 'stargazers_count': 392102, 'license': {'key': 'mit'}, 'pushed_at': 'x', 'language': 'TypeScript'}

    meta = github_metadata(Client(), 'openclaw/openclaw')
    assert meta['language'] == 'typescript' and meta['stars'] == 392102
    from ingest.utils.github import language_label
    assert language_label('C++') == 'cpp' and language_label('Jupyter Notebook') == 'jupyter_notebook'
