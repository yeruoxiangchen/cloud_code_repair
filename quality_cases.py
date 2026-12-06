"""Small explicit contracts for self-testing, separate from SWE-bench reporting."""


def custom_cases():
    return [
        {"id": "business_shipping", "source": "def fee(amount):\n    return 10\n",
         "issue": "Fix fee(amount). Shipping costs 0 when amount >= 100 and 10 otherwise. Currently fee(150) incorrectly returns 10. Amounts are nonnegative integers. Preserve the inclusive boundary at exactly 100.",
         "canonical": "def fee(amount):\n    if amount >= 100:\n        return 0\n    return 10\n",
         "tests": "", "hidden": """import unittest
from app import fee
class Heldout(unittest.TestCase):
    def test_values(self):
        for value, expected in [(0,10),(50,10),(99,10),(100,0),(101,0),(150,0),(999,0)]:
            with self.subTest(value=value): self.assertEqual(fee(value), expected)
"""},
        {"id": "solution_timeout", "source": "class Solution:\n    def resolveTimeout(self, value, default=30):\n        return value or default\n",
         "issue": "Fix Solution.resolveTimeout(value, default=30). Only None uses default. Explicit zero disables timeout and returns zero. All other integer values are preserved. resolveTimeout(0,9) must return 0, None with default 9 returns 9, and 12 returns 12.",
         "canonical": "class Solution:\n    def resolveTimeout(self, value, default=30):\n        return default if value is None else value\n",
         "tests": "", "hidden": """import unittest
from app import Solution
class Heldout(unittest.TestCase):
    def test_values(self):
        for value, default, expected in [(None,9,9),(0,9,0),(12,9,12),(1,0,1),(-1,9,-1),(None,0,0)]:
            with self.subTest(value=value): self.assertEqual(Solution().resolveTimeout(value,default),expected)
"""},
        {"id": "solution_linked_list", "source": "class ListNode:\n    def __init__(self, val=0, next=None):\n        self.val, self.next = val, next\n\nclass Solution:\n    def reverseList(self, head):\n        return head\n",
         "issue": "Fix Solution.reverseList(head): reverse a singly linked list in place and return the new head. Nodes use ListNode.val and ListNode.next, defined in app.py. Input 1->2->3 must become 3->2->1. Empty input returns None; a single node is preserved. Do not create cycles or change node values.",
         "canonical": "class ListNode:\n    def __init__(self, val=0, next=None):\n        self.val, self.next = val, next\n\nclass Solution:\n    def reverseList(self, head):\n        previous = None\n        while head is not None:\n            following = head.next\n            head.next = previous\n            previous, head = head, following\n        return previous\n",
         "tests": "", "hidden": """import unittest
from app import ListNode, Solution
class Heldout(unittest.TestCase):
    def test_lists(self):
        for values in [[],[1],[1,2,3],[0,0,1],list(range(8))]:
            nodes=[ListNode(v) for v in values]
            for a,b in zip(nodes,nodes[1:]): a.next=b
            original_values={id(node):node.val for node in nodes}
            head=Solution().reverseList(nodes[0] if nodes else None)
            self.assertIs(head,nodes[-1] if nodes else None)
            output=[]; seen=set()
            while head is not None:
                self.assertNotIn(id(head),seen); seen.add(id(head)); output.append(head.val); head=head.next
                self.assertLessEqual(len(output),len(values))
            self.assertEqual(output,values[::-1]); self.assertEqual(seen,{id(n) for n in nodes})
            self.assertEqual({id(node):node.val for node in nodes},original_values)
"""},
        {"id": "solution_binary_tree", "source": "class TreeNode:\n    def __init__(self, val=0, left=None, right=None):\n        self.val, self.left, self.right = val, left, right\n\nclass Solution:\n    def maxDepth(self, root):\n        return 0 if root is None else 1\n",
         "issue": "Fix Solution.maxDepth(root), returning the number of nodes on the longest root-to-leaf path. TreeNode is defined in app.py. Empty tree depth is 0, single node depth is 1, a chain of three nodes has depth 3, and a root with two leaf children has depth 2. Preserve the tree structure.",
         "canonical": "class TreeNode:\n    def __init__(self, val=0, left=None, right=None):\n        self.val, self.left, self.right = val, left, right\n\nclass Solution:\n    def maxDepth(self, root):\n        return 0 if root is None else 1+max(self.maxDepth(root.left),self.maxDepth(root.right))\n",
         "tests": "", "hidden": """import unittest
from app import TreeNode, Solution
class Heldout(unittest.TestCase):
    def test_trees(self):
        def snapshot(node):
            return None if node is None else (id(node), node.val, snapshot(node.left), snapshot(node.right))
        cases=[(None,0),(TreeNode(1),1),(TreeNode(1,TreeNode(2),TreeNode(3)),2),
               (TreeNode(1,TreeNode(2,TreeNode(3))),3),(TreeNode(1,None,TreeNode(2,None,TreeNode(3,None,TreeNode(4)))),4)]
        for root,depth in cases:
            before=snapshot(root)
            self.assertEqual(Solution().maxDepth(root),depth)
            self.assertEqual(snapshot(root),before)
"""},
    ]
